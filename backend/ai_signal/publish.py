import sqlite3
from collections.abc import Callable
from contextlib import closing
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

from jinja2 import TemplateError

from .approvals import record_snapshot_receipt
from .automatic_stages import automatic_directory, run_automatic_stage, stage_error_code
from .brief import SECTIONS, Window, utc_text
from .collection_diagnostics import COLLECTION_ERRORS
from .file_output import write_text_atomically
from .github_history import GitHubHistoryConflict
from .issue_deletion import cleanup_locked, resume_public_deletion
from .runtime_settings import RuntimeSettings
from .production import PreparedDraft, prepare_automatic_draft, verified_automatic_artifacts
from .publication_files import (
    PageMarker, backup_published, checked_page_marker, page_marker, publication_locks, publication_paths, read_marker,
)
from .render import render_page
from .storage import (
    initialize, latest_issue_deletion, mark_published, matches_prepared_edition, pending_public_deletion, read_edition, read_published_history,
    read_section_status, recent_github, record_run, save_edition,
)
from .task_records import TaskRecords


PUBLISH_ERRORS = (OSError, ValueError, OverflowError, sqlite3.Error, TemplateError)


def publication_error_code(error: Exception) -> str:
    return stage_error_code(error)


class PublicationFailure(ValueError):
    def __init__(self, stage: str, error: Exception):
        self.stage = stage
        detail = COLLECTION_ERRORS.get(publication_error_code(error), "请查看期次采集诊断。") if stage == "collect" else error
        super().__init__(f"{stage} 阶段（{detail}）")


def current_publication(db: sqlite3.Connection, output: Path) -> PageMarker | None:
    if pending_public_deletion(db):
        raise ValueError("公开首页有待恢复的删除操作。")
    marker, recorded = checked_page_marker(db, output)
    if marker is not None and recorded is None:
        mark_published(db, marker.edition_date, marker.published_at)
        print(f"依首页标记恢复 {marker.edition_date} 期发布时间 {marker.published_at}")
    if marker:
        record_scheduled_evidence(db, marker)
    return marker


def needs_automatic_analysis(db: sqlite3.Connection, directory: Path, edition_date: str) -> bool:
    return (not (directory / "analysis.json").exists()
            and db.execute("SELECT 1 FROM editions WHERE edition_date = ?", (edition_date,)).fetchone() is None)


def run_publication(db: sqlite3.Connection, date_text: str, window: Window, private: Path,
                    output: Path, staging: Path, *, refresh_page: bool = False,
                    approved: PreparedDraft | None = None,
                    on_published: Callable[[PageMarker], None] | None = None, automatic: bool = False,
                    scheduled_token: str | None = None, retry_automatic: bool = False,
                    clock: Callable[[], datetime] | None = None, settings: RuntimeSettings | None = None) -> None:
    if pending_public_deletion(db):
        raise ValueError("公开首页有待恢复的删除操作。")
    now = clock if clock is not None else lambda: datetime.now(UTC)
    started = now()
    backups = private / "backups"
    stage = "check"
    automatic_task = None
    reusable = None
    try:
        page = read_marker(output) if refresh_page else current_publication(db, output)
        latest = db.execute(
            """SELECT edition_date, published_at_utc FROM editions
               WHERE published_at_utc IS NOT NULL ORDER BY edition_date DESC LIMIT 1"""
        ).fetchone()
        latest_date = latest["edition_date"] if latest else None
        if refresh_page:
            if (page is None or page.edition_date != date_text or latest_date != date_text
                    or page.published_at != latest["published_at_utc"]):
                raise ValueError("刷新日期、首页标记与数据库最新已发布期次或发布时间不一致")
        elif latest_date and latest_date > date_text:
            raise ValueError(f"已有较新期次 {latest_date}")
        new_issue = page is None or page.edition_date != date_text
        if new_issue and on_published is not None and approved is None:
            raise ValueError("待补备份的首页标记已变化")
        if new_issue and approved is None:
            directory = automatic_directory(db, settings.path, date_text)
        edition, stored = read_edition(db, date_text) if new_issue else (None, [])
        stage = "github_history"
        history = recent_github(db, date_text) if new_issue else None
        stale_prepared = history is not None and history.includes_stored(stored)
        replace_prepared = False
        if automatic and not refresh_page:
            records = TaskRecords(db, date_text, clock=lambda: utc_text(now()))
            if new_issue and latest_date != date_text:
                task = records.task()
                replace_prepared = stale_prepared and (retry_automatic or (
                    scheduled_token is None and task is not None and task["initiated_by"] == "automatic"
                    and task["automatic_status"] in ("failed", "interrupted")
                ))
                if replace_prepared:
                    reusable = set()
                elif edition is None:
                    reusable = verified_automatic_artifacts(date.fromisoformat(date_text), directory, history)
                needs_analysis = reusable is not None and "analyze" not in reusable
                stage = "check"
                if scheduled_token is None and not records.claim_automatic(needs_analysis=needs_analysis):
                    record_run(db, date_text, started, outcome="skipped_manual")
                    print(f"{date_text} 期由人工处理，已跳过")
                    return
                automatic_task = records
                if scheduled_token is not None and needs_analysis:
                    with db:
                        if retry_automatic or not records.task()["requested_model"]:
                            records.model_for_request(refresh=retry_automatic)
            elif not new_issue:
                task = records.task()
                if task is not None and task["automatic_status"] is not None:
                    automatic_task = records
        if new_issue or refresh_page:
            if new_issue and latest_date == date_text:
                raise ValueError("数据库已有该期发布记录，请从备份恢复首页")
            if new_issue and approved is not None:
                stage = "github_history"
                if history.includes_draft(approved.items):
                    raise GitHubHistoryConflict()
                replace_prepared = stale_prepared
                stage = "match_prepared"
                if edition is not None and not replace_prepared and not matches_prepared_edition(
                    edition, stored, read_section_status(db, date_text), window, approved.items, approved.section_status,
                ):
                    raise ValueError("同日数据库准备稿与获批草稿不一致")
            if stale_prepared and not replace_prepared:
                stage = "github_history"
                raise GitHubHistoryConflict()
            if page is not None:
                stage = "backup" if refresh_page else "backup_previous"
                snapshot = backup_published(db, output, backups, page)
                if not refresh_page:
                    mark_snapshot_status(db, page, "complete")
                print(f"已核对当前首页备份（{snapshot}）")
            stage = "prepare"
            if refresh_page:
                edition, stored = read_edition(db, date_text)
            if edition is None or replace_prepared:
                if refresh_page:
                    raise ValueError("刷新期次没有对应的 SQLite 数据")
                def run_stage(name, path, produce):
                    nonlocal stage
                    stage = name
                    if automatic_task is not None:
                        return run_automatic_stage(automatic_task, scheduled_token, name, path, produce, private=private)
                    return produce() if produce is not None else None

                draft = approved or prepare_automatic_draft(
                    date.fromisoformat(date_text), directory, run_stage,
                    model=automatic_task.task()["requested_model"] if automatic_task else None, reusable=reusable,
                    settings=settings,
                )
                stage = "github_history"
                if approved is None and recent_github(db, date_text).includes_draft(draft.items):
                    raise GitHubHistoryConflict()
                stage = "store"
                if automatic_task is not None:
                    with db:
                        automatic_task.update_automatic("running", stage=stage)
                save_edition(db, date_text, window, draft.items, section_status=draft.section_status,
                             replace_prepared=replace_prepared)
                edition, stored = read_edition(db, date_text)
            states = read_section_status(db, date_text)
            if states.keys() != SECTIONS.keys():
                raise ValueError("数据库缺少正式期次的栏目状态，请使用独立的正式数据库")

            stage = "render"
            marker = page if refresh_page else PageMarker(date_text, new_publication_time(db, date_text, now()), scheduled_token)
            html = render_page(
                edition, stored, published_at=marker.published_at, section_status=states,
                history=read_published_history(db, date_text),
                scheduled_token=marker.scheduled_token,
            )
            if not marker.matches_artifact(page_marker(html)):
                raise ValueError("待发布页面标记与期次不符")
            stage = "replace"
            if read_marker(output) != page:
                raise ValueError("正式首页在准备期间发生变化")
            write_text_atomically(output, html, staging=staging, final_mode=0o644)
            page = marker
            if refresh_page:
                print(f"已刷新 {date_text} 期（{output}），发布时间 {marker.published_at}")
            else:
                stage = "mark_published"
                mark_published(db, date_text, marker.published_at)
                record_scheduled_evidence(db, marker)
                print(f"已发布 {date_text} 期（{output}）")
        else:
            print(f"正式首页已是 {date_text} 期，发布时间 {page.published_at}")
        if not refresh_page:
            if on_published is not None:
                stage = "record_publication"
                on_published(page)
            if automatic_task is not None:
                with db:
                    automatic_task.update_automatic("published", backup="running")
            stage = "backup"
            snapshot = backup_published(db, output, backups, page)
            if automatic:
                mark_snapshot_status(db, page, "complete")
            print(f"本期备份（{snapshot}）")
    except PUBLISH_ERRORS as error:
        try:
            if automatic and not refresh_page:
                record_automatic_failure(db, output, date_text, stage, automatic_task,
                                         publication_error_code(error))
            record_run(db, date_text, started, failure_stage=stage,
                       error=publication_error_code(error) if stage in ("collect", "github_history")
                       or scheduled_token is not None else str(error)[:300])
        except sqlite3.Error:
            print("发布运行记录写入失败")
        raise PublicationFailure(stage, error) from error
    record_run(db, date_text, started)


def new_publication_time(db, day, now):
    previous = db.execute("""SELECT MAX(swap.published_at_utc) FROM published_issue_deletions AS swap
                             JOIN issue_deletions AS removal USING (id)
                             WHERE swap.committed = 1 AND removal.edition_date = ?""", (day,)).fetchone()[0]
    stamp = utc_text(now)
    if previous is not None and stamp <= previous:
        return utc_text(datetime.fromisoformat(previous) + timedelta(seconds=1))
    return stamp


def record_scheduled_evidence(db: sqlite3.Connection, marker: PageMarker, *, backed_up: bool = False) -> None:
    if marker.scheduled_token is None:
        return
    with db:
        db.execute(
            """UPDATE scheduled_publication_attempts
               SET published_at_utc = ?, backup_status = CASE WHEN ? THEN 'complete' ELSE backup_status END
               WHERE publication_token = ? AND status = 'running'
                 AND scheduled_at_utc IN (SELECT scheduled_at_utc FROM scheduled_publications WHERE edition_date = ?)
                 AND (published_at_utc IS NULL OR published_at_utc = ?)""",
            (marker.published_at, backed_up, marker.scheduled_token, marker.edition_date, marker.published_at),
        )


def mark_snapshot_status(db: sqlite3.Connection, marker: PageMarker, state: str) -> None:
    if state == "complete":
        record_scheduled_evidence(db, marker, backed_up=True)
    record_snapshot_receipt(db, marker.edition_date, marker.published_at, state)
    records = TaskRecords(db, marker.edition_date)
    task = records.task()
    if task is not None and task["automatic_status"] is not None:
        with db:
            records.update_automatic("published", backup=state)


def record_automatic_failure(db, output, edition_date, stage, automatic_task, error=None) -> None:
    try:
        page, _ = checked_page_marker(db, output)
    except (ValueError, OSError):
        page = None
    if page is not None and page.edition_date == edition_date:
        if stage == "backup":
            mark_snapshot_status(db, page, "failed")
        elif automatic_task is not None:
            with db:
                automatic_task.update_automatic("published", stage=stage, backup="queued")
    elif automatic_task is not None:
        with db:
            automatic_task.interrupt_automatic_stages()
            automatic_task.update_automatic("failed", stage=stage, error=error)


def publish(edition_date: date, db_path: Path, output: Path, *, refresh_page: bool = False) -> None:
    db_path, output, staging = publication_paths(db_path, output)
    if refresh_page and not db_path.is_file():
        raise ValueError("刷新需要已有的正式数据库")
    window = Window.for_date(edition_date)
    if window.end > datetime.now(UTC):
        raise ValueError("该期北京时间 08:00 截止点尚未到达")
    with publication_locks(db_path, output, staging), closing(sqlite3.connect(db_path)) as db:
        initialize(db)
        operation = resume_public_deletion(db, output, staging)
        if operation:
            cleanup_locked(db, operation, db_path, output, staging)
        deletion = latest_issue_deletion(db, edition_date.isoformat())
        if deletion and deletion["status"] == "pending":
            raise ValueError("该期正在清理私有产物，请完成清理后再制作。")
        run_publication(db, edition_date.isoformat(), window, db_path.parent, output, staging,
                        refresh_page=refresh_page, automatic=True, settings=RuntimeSettings(db_path))
