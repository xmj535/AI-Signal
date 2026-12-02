import json
import re
import sqlite3
from contextlib import ExitStack, closing, contextmanager, nullcontext
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path
from time import perf_counter, time

from . import production
from .runtime_settings import RuntimeSettings
from .analysis_data import read_json
from .analysis_diagnostics import AnalysisError, AnalysisErrorCode, diagnostic_fields, observe_analysis_response
from .approvals import PENDING_APPROVAL, ApprovalRecords, approval_pending
from .brief import Window, utc_text
from .collection_diagnostics import collection_record
from .deepseek_usage import record_requests
from .file_output import write_text_atomically
from .github_history import CONFLICT, UNAVAILABLE, GitHubHistoryConflict, GitHubHistoryUnavailable
from .issue_deletion import DeletionConflict, accept_deletion, cleanup_locked, resume_public_deletion
from .model_selection import MODELS, InvalidModelConfiguration, default_model, save_default_model, validate_selection
from .publication_files import (
    PageMarker, PublicationBusy, checked_page_marker, publication_locks, publication_paths, publication_snapshot,
)
from .publish import PublicationFailure, publication_error_code, run_publication
from .stage_summary import analysis_summary, collection_summary, file_sha, section_summary
from .storage import (
    TASK_CAN_RESUME, initialize, latest_issue_deletion, latest_published_date, pending_deletion_cleanups,
    pending_public_deletion, recent_github,
)
from .task_records import STAGES, TaskRecords, timestamp


ARTIFACT_ERRORS = (OSError, ValueError, OverflowError)
PENDING_TASK = f"""
    SELECT * FROM production_tasks
    WHERE restore_hold = 0 AND ({TASK_CAN_RESUME})
      AND NOT EXISTS (
          SELECT 1 FROM scheduled_publications AS trigger
          JOIN scheduled_publication_attempts AS attempt USING (scheduled_at_utc)
          WHERE trigger.edition_date = production_tasks.edition_date
            AND attempt.status IN ('running', 'queued')
      )
    ORDER BY action_claimed DESC, (status = 'running') DESC, updated_at_utc, edition_date LIMIT 1
"""


class ActionConflict(ValueError):
    """The requested action is stale or incompatible with the current task."""


class InvalidApproval(ValueError):
    """The approved version or one of its evidence digests is no longer valid."""


@dataclass(frozen=True)
class PublicationState:
    marker: PageMarker | None
    latest_date: str | None

    def published_at(self, edition_date: str, recorded: str | None) -> str | None:
        if self.marker and edition_date == self.marker.edition_date:
            return self.marker.published_at
        return recorded

    def allows_production(self, edition_date: str) -> bool:
        return self.latest_date is None or edition_date > self.latest_date


def check_window(edition_date: date) -> None:
    if Window.for_date(edition_date).end > datetime.now(UTC):
        raise ValueError("该期北京时间 08:00 截止点尚未到达")


class DraftWorkflow:
    """Create and prepare private drafts for a formal publication target."""

    def __init__(self, db_path: Path, output: Path):
        self.db_path, self.output, self.staging = publication_paths(db_path, output)
        self.artifact_root = (self.db_path.parent / "drafts" / self.db_path.name).resolve()
        if (self.artifact_root.is_relative_to(self.output.parent)
                or self.output.parent.is_relative_to(self.artifact_root)):
            raise ValueError("待审产物必须位于公开目录之外")

    @contextmanager
    def _locked_records(self, edition_date: date):
        check_window(edition_date)
        with publication_locks(self.db_path, self.output, self.staging):
            with closing(sqlite3.connect(self.db_path)) as db:
                initialize(db)
                self.recover_public_deletion(db)
                self._check_deletion(db, edition_date.isoformat())
                yield TaskRecords(db, edition_date.isoformat())

    def initialize_storage(self) -> None:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.db_path)) as db:
            initialize(db)

    @contextmanager
    def read_database(self):
        with closing(sqlite3.connect(self.db_path.as_uri() + "?mode=ro", uri=True)) as db:
            db.row_factory = sqlite3.Row
            with db:
                db.execute("BEGIN")
                yield db

    def publication_state(self, db: sqlite3.Connection) -> PublicationState:
        if pending_public_deletion(db):
            raise ActionConflict("公开首页更新待恢复，请在期次列表查看或重试。")
        try:
            marker, _ = checked_page_marker(db, self.output)
        except (OSError, ValueError) as error:
            raise ActionConflict("无法核对正式首页，请检查首页与数据库。") from error
        latest = latest_published_date(db)
        if marker and (latest is None or marker.edition_date > latest):
            latest = marker.edition_date
        return PublicationState(marker, latest)

    @contextmanager
    def _write_database(self):
        with closing(sqlite3.connect(self.db_path)) as db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys = ON")
            yield db

    def create_task(self, edition_date: date, *, initiated_by: str = "manual") -> dict:
        if initiated_by not in ("manual", "automatic"):
            raise ValueError("制作任务的发起方式必须为 manual 或 automatic")
        with self._locked_records(edition_date) as records:
            with records.db:
                records.create(initiated_by)
            return records.snapshot(str(self.artifact_root))

    def get_task(self, edition_date: date) -> dict | None:
        if not self.db_path.is_file():
            return None
        with self.read_database() as db:
            if db.execute("SELECT 1 FROM sqlite_master WHERE name = 'production_tasks'").fetchone():
                return TaskRecords(db, edition_date.isoformat()).snapshot(str(self.artifact_root))
        return None

    def read_draft(self, edition_date: date, version: int, *, allow_previous: bool = False,
                   generation: str = "") -> production.PreparedDraft:
        """Check the current review version and validate its immutable artifacts without writing."""
        with self.read_database() as db:
            records = TaskRecords(db, edition_date.isoformat())
            task = records.task()
            self._check_deletion(db, edition_date.isoformat(), generation)
            if task is None or not version:
                raise ValueError("草稿版本已失效，请返回详情刷新")
            execution = _DraftExecution(records, self.artifact_root, edition_date, RuntimeSettings(self.db_path))
            if allow_previous and db.execute(
                "SELECT 1 FROM publication_approvals WHERE edition_date = ? AND version = ? AND error = ?",
                (edition_date.isoformat(), version, CONFLICT),
            ).fetchone():
                return execution.previous_draft(version)
            if task["draft_version"] != version:
                raise ValueError("草稿版本已失效，请返回详情刷新")
            if task["status"] == "ready_for_review" and not task["pending_action"]:
                return execution.verified_draft(task)
            if allow_previous and task["status"] in ("failed", "interrupted") and not task["pending_action"]:
                return execution.previous_draft(version)
            raise ValueError("草稿版本已失效，请返回详情刷新")

    def submit_publication(self, edition_date: date, version: int | None, *, retry: bool = False,
                           generation: str = "") -> None:
        check_window(edition_date)
        day = edition_date.isoformat()
        with self._write_database() as db, db:
            db.execute("BEGIN IMMEDIATE")
            self._check_deletion(db, day, generation)
            publication = self.publication_state(db)
            records = TaskRecords(db, day)
            approvals = ApprovalRecords(db, day)
            task, approval = records.task(), approvals.latest()
            if not version or task is None or task["draft_version"] != version:
                raise ActionConflict("草稿版本已变更，请刷新后重新预览。")
            if task["initiated_by"] != "manual":
                raise ActionConflict("该期已有自动发布任务，由 CLI 处理。")
            edition = db.execute("SELECT published_at_utc FROM editions WHERE edition_date = ?", (day,)).fetchone()
            published = publication.published_at(day, edition[0] if edition else None)
            if not publication.allows_production(day) and not published:
                raise ActionConflict("该期无法发布，当前已有较新的正式简报。")
            restored = approval is not None and approval["version"] == version and approval["restore_hold"]
            if restored and published:
                if retry:
                    approvals.mark_published(version, published, "queued")
                return
            if restored and retry:
                raise ActionConflict("这是从历史快照恢复的发布，请重新预览并确认版本。")
            if approval is not None and approval["version"] == version:
                if approval_pending(approval):
                    return
                if approval["status"] == "published":
                    if retry and (approval["backup_status"] == "failed" or (
                            publication.marker and publication.marker.edition_date == day
                            and not self.publication_snapshot(db, publication.marker, current=True))):
                        approvals.update(version, backup_status="queued", error=None, failure_stage=None)
                    return
                if approval["error"] == CONFLICT:
                    raise ActionConflict(str(GitHubHistoryConflict()))
                if retry and approval["error"] == "approval_invalid":
                    raise ActionConflict("获批草稿已失效，请重新预览并确认发布。")
                if approval["error"] != "approval_invalid" and not retry and not restored:
                    return
            elif retry:
                raise ActionConflict("该版本尚未获批，请先预览并确认发布。")

            if not publication.allows_production(day):
                raise ActionConflict("该期无法发布，当前已有同期或较新的正式简报。")
            if task["status"] != "ready_for_review" or task["pending_action"]:
                raise ActionConflict("草稿尚未就绪或有操作正在执行，请刷新期次详情。")
            if restored:
                approvals.update(version, restore_hold=0, status="queued", started_at_utc=None, finished_at_utc=None,
                                 error=None, failure_stage=None)
            elif retry:
                approvals.update(version, status="queued", started_at_utc=None, finished_at_utc=None,
                                 error=None, failure_stage=None)
            else:
                attempts = {row["id"]: row for row in records.attempts()}
                digests = tuple(attempts[task[f"{stage}_attempt_id"]]["sha256"]
                                if task[f"{stage}_attempt_id"] in attempts else None for stage in STAGES)
                if any(not digest for digest in digests):
                    raise ActionConflict("草稿缺少可核对的产物，请重新预览。")
                approvals.approve(version, digests)

    def run_task(self, edition_date: date) -> dict:
        """Run an existing task, or create it as manual. Reconcile interrupted work."""
        return self._run(edition_date, retry=False)

    def retry_task(self, edition_date: date) -> dict:
        """Explicitly retry a failed or interrupted task after checking its artifacts."""
        return self._run(edition_date, retry=True)

    def submit_action(self, edition_date: date, action: str, *, version: int | None = None,
                      attempt_count: int | None = None, model: str | None = None,
                      switch_model: bool = False, displayed_default: str | None = None,
                      generation: str = "") -> None:
        """Persist a workbench action in a short transaction, without running production."""
        check_window(edition_date)
        selection = validate_selection(model)
        day = edition_date.isoformat()
        with self._write_database() as db, db:
            db.execute("BEGIN IMMEDIATE")
            self._check_deletion(db, day, generation)
            publication = self.publication_state(db)
            records = TaskRecords(db, day)
            task = records.task()
            if task is not None and task["initiated_by"] == "automatic":
                if action == "start":
                    return
                raise ActionConflict("该期已有自动发布任务，由 CLI 处理。")
            if not publication.allows_production(day):
                published = db.execute("SELECT published_at_utc FROM editions WHERE edition_date = ?",
                                       (day,)).fetchone()
                if action == "start" and (task or publication.published_at(day, published[0] if published else None)):
                    return
                raise ActionConflict("只能制作晚于最新已发布期次的简报。")

            if action == "resume_restored":
                if task is None or not task["restore_hold"]:
                    raise ActionConflict("该期暂无待确认的恢复动作。")
                records.release_snapshot_hold()
                return
            if task is not None and task["restore_hold"]:
                if action == "start":
                    return
                raise ActionConflict("请先确认是否继续历史快照中的制作动作。")
            approval = ApprovalRecords(db, day).latest()
            if approval_pending(approval):
                if action == "start":
                    return
                raise ActionConflict("该期正在发布，请等待当前操作结束。")
            if action == "start":
                if task is None:
                    records.create("manual")
                elif task["status"] != "queued" or task["pending_action"]:
                    return
            else:
                self._check_action(records, task, action, version, attempt_count)
                if task["pending_action"] == action:
                    return
            reusable = action == "retry" and task["analyze_attempt_id"] is not None
            if switch_model:
                previous = records.active_analysis_summary(task).get("model") if reusable else None
                if not previous or not selection or selection == previous:
                    raise ValueError("请选择与原整理结果不同的模型。")
            chosen = selection
            if not chosen:
                try:
                    chosen = default_model(db)[0]
                except InvalidModelConfiguration as error:
                    if not reusable:
                        if displayed_default:
                            previous = MODELS.get(displayed_default, "页面所示模型")
                            raise ActionConflict(f"默认模型已从 {previous} 改为无效配置，请核对后重新提交。{error}") from error
                        raise
                if not reusable and displayed_default is not None and displayed_default != chosen:
                    previous = MODELS.get(displayed_default, "页面所示模型" if displayed_default else "无效配置")
                    raise ActionConflict(f"默认模型已从 {previous} 改为 {MODELS.get(chosen, chosen)}，请核对后重新提交")
            recollect = (action == "regenerate" and approval is not None
                         and approval["version"] == version and approval["error"] == CONFLICT)
            records.queue_action(action, chosen, explicit=selection is not None, recollect=recollect)

    def set_default_model(self, model: str | None) -> None:
        with self._write_database() as db, db:
            save_default_model(db, model)

    @staticmethod
    def _check_action(records, task, action, version, attempt_count) -> None:
        if task is None:
            raise ActionConflict("该期暂无任务，请返回期次列表。")
        if action == "regenerate":
            if not version or version != task["draft_version"]:
                raise ActionConflict("草稿版本已变更，请刷新期次详情。")
            allowed = task["status"] == "ready_for_review"
        elif action == "retry":
            allowed = task["status"] in ("failed", "interrupted") and attempt_count == len(records.attempts())
        else:
            raise ValueError("未知的制作操作")
        if task["pending_action"] == action:
            return
        if task["pending_action"] or not allowed:
            raise ActionConflict("任务状态已变更，请刷新期次详情。")

    def process_next(self) -> bool:
        """Claim one queued or interrupted execution under the shared publication locks."""
        with self.read_database() as db:
            swapping = pending_public_deletion(db)
            cleanup = pending_deletion_cleanups(db, self.output, due=int(time())).fetchone()
        if swapping or cleanup:
            with publication_locks(self.db_path, self.output, self.staging), self._write_database() as db:
                if self.recover_public_deletion(db):
                    return True
                if cleanup and cleanup_locked(db, cleanup["id"], self.db_path, self.output, self.staging).complete:
                    return True
        with self.read_database() as db:
            if db.execute(PENDING_APPROVAL).fetchone() is None and db.execute(PENDING_TASK).fetchone() is None:
                return False
        with publication_locks(self.db_path, self.output, self.staging), self._write_database() as db:
            if self.recover_public_deletion(db):
                return True
            approval = db.execute(PENDING_APPROVAL).fetchone()
            if approval is not None:
                return self._process_approval(db, approval)
            task = db.execute(PENDING_TASK).fetchone()
            if task is None:
                return False
            day, action = task["edition_date"], task["pending_action"]
            records = TaskRecords(db, day)
            publication = self.publication_state(db)
            if task["automatic_status"] is not None:
                marker = publication.marker
                with db:
                    records.interrupt_automatic_stages()
                    if marker and marker.edition_date == day:
                        records.update_automatic("published", backup="queued")
                    else:
                        records.update_automatic("interrupted", stage=task["automatic_stage"])
                return True
            if not publication.allows_production(day):
                if task["status"] in ("queued", "running"):
                    records.stop(task["current_stage"] or "collect", "failed", "edition_unavailable")
            else:
                if action and not task["action_claimed"]:
                    records.claim_action(action)
                execution = _DraftExecution(records, self.artifact_root, date.fromisoformat(day), RuntimeSettings(self.db_path))
                queued = records.task()["status"] == "queued"
                execution.resume(retry=queued and action == "retry",
                                 candidates_only=action == "regenerate" and not task["recollect_on_claim"],
                                 switch_on_retry=action == "retry" and bool(task["explicit_model"]))
            if action:
                records.finish_action()
            return True

    @staticmethod
    def _check_deletion(db, day, generation=None):
        if pending_public_deletion(db):
            raise ActionConflict("公开首页更新待恢复，请在期次列表查看或重试。")
        deletion = latest_issue_deletion(db, day)
        if deletion and deletion["status"] == "pending":
            raise ActionConflict("该期正在清理私有产物，请完成清理后再制作。")
        if generation is not None and generation != (deletion["id"] if deletion else ""):
            raise ActionConflict("期次已变更，请刷新后再操作。")

    def delete_issue(self, edition_date, generation, confirmation):
        day = edition_date.isoformat()
        with publication_locks(self.db_path, self.output, self.staging), self._write_database() as db:
            self.recover_public_deletion(db)
            with ExitStack() as unregistered:
                with db:
                    db.execute("BEGIN IMMEDIATE")
                    marker = self.publication_state(db).marker
                    operation = accept_deletion(db, day, generation, confirmation, marker=marker,
                                                output=self.output, staging=self.staging,
                                                private=self.db_path.parent, db_name=self.db_path.name,
                                                on_abandon=unregistered.callback)
                unregistered.pop_all()
            self.recover_public_deletion(db)
            return cleanup_locked(db, operation, self.db_path, self.output, self.staging)

    def retry_deletion_cleanup(self, edition_date, operation):
        with publication_locks(self.db_path, self.output, self.staging), self._write_database() as db:
            day = edition_date.isoformat()
            row = latest_issue_deletion(db, day)
            if row is None:
                raise LookupError(edition_date)
            committed = db.execute("""SELECT 1 FROM published_issue_deletions AS swap
                                       JOIN issue_deletions AS removal USING (id)
                                       WHERE swap.id = ? AND removal.edition_date = ? AND removal.status = 'complete'
                                         AND swap.committed = 1 AND swap.output_path = ?""",
                                   (operation, day, str(self.output))).fetchone()
            if row["id"] != operation and not committed:
                raise ActionConflict("清理记录已变更，请刷新后再操作。")
            self.recover_public_deletion(db)
            if not committed and TaskRecords(db, day).task() is not None:
                raise ActionConflict("期次已重建，请刷新期次列表。")
            return cleanup_locked(db, operation, self.db_path, self.output, self.staging)

    def recover_public_deletion(self, db):
        try:
            return resume_public_deletion(db, self.output, self.staging)
        except DeletionConflict as error:
            raise ActionConflict(str(error)) from error

    def publication_snapshot(self, db, marker, *, current):
        try:
            return publication_snapshot(db, self.output, self.db_path.parent / "backups", marker, current=current)
        except (OSError, ValueError, sqlite3.Error):
            return None

    def _process_approval(self, db: sqlite3.Connection, approval: sqlite3.Row) -> bool:
        day, version = approval["edition_date"], approval["version"]
        approvals = ApprovalRecords(db, day)
        publication = self.publication_state(db)
        edition = db.execute("SELECT published_at_utc FROM editions WHERE edition_date = ?", (day,)).fetchone()
        published = publication.published_at(day, edition[0] if edition else None)
        current = publication.marker and publication.marker.edition_date == day and publication.latest_date == day
        if published and not current:
            self._check_published_snapshot(db, approvals, version, published)
            return True

        approved = None
        if not current:
            if not publication.allows_production(day):
                with db:
                    approvals.update(version, status="failed", finished_at_utc=timestamp(), failure_stage="check",
                                     error="edition_unavailable")
                return True
            records = TaskRecords(db, day)
            try:
                approved = _DraftExecution(records, self.artifact_root, date.fromisoformat(day), RuntimeSettings(self.db_path)).approved_draft(approval)
            except InvalidApproval:
                with db:
                    approvals.update(version, status="failed", finished_at_utc=timestamp(), failure_stage="approval",
                                     error="approval_invalid")
                return True
            with db:
                approvals.update(version, status="running", started_at_utc=approval["started_at_utc"] or timestamp())

        def record_publication(marker: PageMarker):
            with db:
                approvals.mark_published(version, marker.published_at, "running")

        try:
            run_publication(db, day, Window.for_date(date.fromisoformat(day)), self.db_path.parent,
                            self.output, self.staging, approved=approved, on_published=record_publication)
        except PublicationFailure as error:
            return self._record_publication_failure(db, approvals, version, error.stage,
                                                    publication_error_code(error.__cause__))

        marker = self.publication_state(db).marker
        with db:
            approvals.mark_published(version, marker.published_at, "complete")
        return True

    def _record_publication_failure(self, db, approvals, version, stage, code) -> bool:
        marker = self.publication_state(db).marker
        if marker is not None and marker.edition_date == approvals.day:
            with db:
                approvals.mark_published(
                    version, marker.published_at, "failed" if stage == "backup" else "queued", failure_stage=stage,
                    error="backup_failed" if stage == "backup" else "publication_reconcile",
                )
            return stage == "backup"
        reason = {"match_prepared": "prepared_conflict", "github_history": code}.get(stage, "publish_failed")
        with db:
            approvals.update(version, status="failed", finished_at_utc=timestamp(), failure_stage=stage,
                             error=reason)
        return True

    def _check_published_snapshot(self, db, approvals, version, published) -> None:
        try:
            if not self.publication_snapshot(db, PageMarker(approvals.day, published), current=False):
                raise ValueError("备份期次或时间不一致")
        except (OSError, ValueError, sqlite3.Error):
            with db:
                approvals.mark_published(version, published, "failed", failure_stage="backup", error="backup_failed")
        else:
            with db:
                approvals.mark_published(version, published, "complete")

    def _run(self, edition_date: date, *, retry: bool) -> dict:
        with self._locked_records(edition_date) as records:
            task = records.task()
            if task is None:
                if retry:
                    raise ValueError("找不到要重试的制作任务")
                with records.db:
                    records.create("manual")
            elif (task["pending_action"] or task["restore_hold"] or task["automatic_status"] is not None
                  or approval_pending(ApprovalRecords(records.db, edition_date.isoformat()).latest())):
                raise PublicationBusy("该期已有工作台操作等待执行")
            execution = _DraftExecution(records, self.artifact_root, edition_date, RuntimeSettings(self.db_path))
            execution.resume(retry=retry)
            return records.snapshot(str(self.artifact_root))


class _StageStopped(Exception):
    """A stage failure has already been persisted."""


class _DraftExecution:
    def __init__(self, records: TaskRecords, root: Path, edition_date: date, settings: RuntimeSettings):
        self.settings = settings
        self.records = records
        self.root = root
        self.day = edition_date
        self.active: dict[str, sqlite3.Row] = {}
        self.record_reuse = False
        self.collected = None
        self.checked_items = None
        self.result = None
        self.validated_version = None

    def verified_draft(self, task: sqlite3.Row) -> production.PreparedDraft:
        return self._checked_draft(task, task["draft_version"], self.records.attempts())

    def previous_draft(self, version: int) -> production.PreparedDraft:
        rows = self.records.attempts()
        chain = self.records.verified_version(version)
        if chain is None:
            chain = self._legacy_chain(version, rows)
        if chain is None:
            raise InvalidApproval("没有可核对的旧稿，请返回详情")
        return self._checked_draft(chain, version, rows)

    def _legacy_chain(self, version: int, rows: list[sqlite3.Row]) -> dict | None:
        # Only successful, freshly written validation attempts advanced the legacy version.
        validated = [row for row in rows if row["stage"] == "validate" and row["status"] == "success"]
        if len(validated) != self.records.task()["draft_version"] or version > len(validated):
            return None
        child = validated[version - 1]
        chain = {"validate_attempt_id": child["id"]}
        for stage in ("analyze", "collect"):
            parent = next((row for row in reversed(rows) if row["id"] < child["id"]
                           and row["stage"] == stage and row["status"] in ("success", "reused")
                           and row["sha256"] and row["sha256"] == child["input_sha256"]), None)
            if parent is None:
                return None
            chain[f"{stage}_attempt_id"] = parent["id"]
            child = parent
        return chain

    def _checked_draft(self, chain, version: int, rows: list[sqlite3.Row]) -> production.PreparedDraft:
        if self._load_active(chain, rows) or "validate" not in self.active:
            raise InvalidApproval("草稿产物无法核对，请返回详情")
        if self.validated_version is not None and self.validated_version != version:
            raise InvalidApproval("草稿版本与校验证据不一致，请返回详情")
        items, states = self.result
        return production.PreparedDraft(
            self._path(self.active["collect"]), self._path(self.active["analyze"]), items, states,
        )

    def approved_draft(self, approval: sqlite3.Row) -> production.PreparedDraft:
        task = self.records.task()
        if (task is None or task["status"] != "ready_for_review" or task["pending_action"]
                or task["draft_version"] != approval["version"]):
            raise InvalidApproval("获批版本已失效")
        draft = self.verified_draft(task)
        expected = (approval["candidates_sha256"], approval["analysis_sha256"], approval["validation_sha256"])
        if tuple(self.active[stage]["sha256"] for stage in STAGES) != expected:
            raise InvalidApproval("获批草稿摘要已变更")
        return draft

    def resume(self, *, retry: bool, candidates_only: bool = False, switch_on_retry: bool = False) -> None:
        self._reconcile()
        status = self.records.task()["status"]
        if status == "ready_for_review" or (status in ("failed", "interrupted") and not retry):
            return
        if candidates_only and "collect" not in self.active:
            self.records.stop("collect", "failed", "artifact_invalid")
            return
        if switch_on_retry and "analyze" in self.active:
            summary = json.loads(self.active["analyze"]["summary_json"])
            if summary.get("model") != self.records.task()["requested_model"]:
                self.records.discard_analysis()
                self.active.pop("analyze")
                self.active.pop("validate", None)
        if "collect" in self.active:
            try:
                history = recent_github(self.records.db, self.day.isoformat())
            except GitHubHistoryUnavailable:
                self.records.stop("collect", "failed", UNAVAILABLE)
                return
            if "analyze" in self.active:
                stale = history.includes_draft(self.checked_items)
            else:
                stale = history.includes_candidates(self.collected)
            if stale:
                self.records.discard_analysis(recollect=True)
                self.active.clear()
        self.record_reuse = retry or candidates_only
        try:
            production.prepare_draft(self.day, self._attempt, self._validate, self._model_for_request,
                                     settings=self.settings)
        except _StageStopped:
            pass

    def _model_for_request(self) -> str:
        with self.records.db:
            return self.records.model_for_request()

    def _load_active(self, task: sqlite3.Row, rows: list[sqlite3.Row]) -> str | None:
        attempts = {row["id"]: row for row in rows}
        for stage in STAGES:
            active_id = task[f"{stage}_attempt_id"]
            if active_id is None:
                continue
            attempt = attempts.get(active_id)
            try:
                if (attempt is None or attempt["stage"] != stage
                        or attempt["status"] not in ("success", "reused")):
                    raise ValueError("无效的产物记录")
                self._inspect(attempt, expected_sha=attempt["sha256"])
            except ARTIFACT_ERRORS:
                return stage
            self.active[stage] = attempt

        if "status" in task.keys() and task["status"] == "ready_for_review" and "validate" not in self.active:
            return "validate"
        return None

    def _reconcile(self) -> None:
        task = self.records.task()
        attempts = self.records.attempts()
        invalid = self._load_active(task, attempts)
        if invalid:
            if invalid == "analyze":
                rejected = next((row for row in attempts if row["id"] == task["analyze_attempt_id"]
                                 and row["stage"] == "analyze"), None)
                self.records.stop(invalid, "failed", AnalysisErrorCode.ARTIFACT_INVALID.value,
                                  summary={"verification_only": True}, rejected_artifact=rejected)
            else:
                self.records.stop(invalid, "failed", "artifact_invalid")
            return

        for attempt in attempts:
            if attempt["status"] != "running":
                continue
            stage = attempt["stage"]
            original = f"{self.day.isoformat()}/{stage}/{attempt['attempt_number']}.json"
            reused = attempt["artifact_path"] != original
            artifact_exists = False
            try:
                artifact_exists = self._path(attempt).is_file()
                expected_sha = None
                if reused:
                    prior = self.active.get(stage)
                    if prior is None or prior["artifact_path"] != attempt["artifact_path"]:
                        raise ValueError("复用产物与已验证记录不一致")
                    expected_sha = prior["sha256"]
                sha, summary = self._inspect(attempt, expected_sha=expected_sha)
                if stage == "validate" and self.validated_version is not None:
                    if self.validated_version != task["draft_version"] + int(not reused):
                        raise ValueError("草稿版本与校验证据不一致")
            except ARTIFACT_ERRORS:
                if stage == "analyze" and artifact_exists:
                    self.records.stop(stage, "failed", AnalysisErrorCode.ARTIFACT_INVALID.value)
                else:
                    self.records.stop(stage, "interrupted", "incomplete_attempt")
            else:
                self.active[stage] = self.records.succeed(attempt, sha, summary, reused=reused)
            return

    def _path(self, attempt: sqlite3.Row) -> Path:
        stage = attempt["stage"]
        path = self.root / attempt["artifact_path"]
        if (path.parent != self.root / self.day.isoformat() / stage
                or not re.fullmatch(r"[1-9][0-9]*\.json", path.name)
                or path.resolve() != path):
            raise ValueError("产物路径与任务阶段不一致")
        return path

    def _input_sha(self, stage: str) -> str | None:
        index = STAGES.index(stage)
        if index == 0:
            return None
        parent = self.active.get(STAGES[index - 1])
        if parent is None:
            raise ValueError("缺少前一阶段的已验证产物")
        return parent["sha256"]

    def _validate(self, candidates, analysis, date_text):
        def write_verification(path):
            started = perf_counter()
            try:
                self.result = production.read_publication_draft(candidates, analysis, date_text)
            except ARTIFACT_ERRORS as error:
                raise AnalysisError(AnalysisErrorCode.ARTIFACT_INVALID, "无法复核整理产物") from error
            report = self._verification()
            report["version"] = self.records.task()["draft_version"] + 1
            report["elapsed_seconds"] = perf_counter() - started
            write_text_atomically(path, json.dumps(report, ensure_ascii=False, indent=2) + "\n")

        self._attempt("validate", write_verification)
        return self.result

    def _attempt(self, stage, produce) -> Path:
        started = perf_counter()
        existing = self.active.get(stage)
        if existing is not None:
            if self.record_reuse:
                attempt = self.records.start(stage, self._input_sha(stage), reused_path=existing["artifact_path"])
                self.active[stage] = self.records.succeed(
                    attempt, existing["sha256"], (
                        {**json.loads(existing["summary_json"]), "elapsed_seconds": perf_counter() - started}
                        if stage == "validate" else json.loads(existing["summary_json"])
                    ), reused=True,
                )
            return self._path(existing)

        attempt = self.records.start(stage, self._input_sha(stage))
        collected = {}
        observer = (observe_analysis_response(lambda data: self.records.note_analysis_response(attempt["id"], data))
                    if stage == "analyze" else collection_record(self.records, attempt, collected)
                    if stage == "collect" else nullcontext())
        ledger = (record_requests(self.records.db, self.day.isoformat(), "manual", attempt["id"])
                  if stage == "analyze" else nullcontext())
        try:
            path = self._path(attempt)
            path.parent.mkdir(parents=True, exist_ok=True)
            with observer, ledger:
                produced = produce(path)
        except ARTIFACT_ERRORS as error:
            code = (error.code.value if isinstance(error, AnalysisError)
                    else getattr(error, "collection_code", None) or "stage_failed")
            diagnostics = diagnostic_fields(error.summary) if isinstance(error, AnalysisError) else collected
            if stage == "validate":
                code = "draft_validation_failed"
                diagnostics = {"elapsed_seconds": perf_counter() - started}
            self.records.stop(stage, "failed", code, summary=diagnostics or None)
            raise _StageStopped from error
        try:
            sha, summary = self._inspect(attempt)
        except ARTIFACT_ERRORS as error:
            code = AnalysisErrorCode.ARTIFACT_INVALID.value if stage == "analyze" else "stage_failed"
            diagnostics = diagnostic_fields(produced) if stage == "analyze" else collected
            if stage == "validate":
                code = "draft_validation_failed"
                diagnostics = {"elapsed_seconds": perf_counter() - started}
            self.records.stop(stage, "failed", code, summary=diagnostics or None)
            raise _StageStopped from error
        if stage == "analyze" and isinstance(produced, dict):
            summary = {"sections": summary["sections"], **diagnostic_fields(produced)}
        if stage == "collect":
            summary.update(collected)
        if stage == "validate":
            summary["elapsed_seconds"] = perf_counter() - started
        self.active[stage] = self.records.succeed(attempt, sha, summary)
        return path

    def _inspect(self, attempt: sqlite3.Row, *, expected_sha: str | None = None) -> tuple[str, dict]:
        stage = attempt["stage"]
        if attempt["input_sha256"] != self._input_sha(stage):
            raise ValueError("产物的输入摘要与前一阶段不一致")
        path = self._path(attempt)
        sha = file_sha(path)
        if (attempt["status"] != "running" or expected_sha is not None) and sha != expected_sha:
            raise ValueError("产物摘要已变化")
        if stage == "collect":
            edition = production.validate_candidates(path, self.day)
            summary = collection_summary(path, edition)
            self.collected = edition
            return sha, summary

        candidates = self._path(self.active["collect"])
        if file_sha(candidates) != self.active["collect"]["sha256"]:
            raise ValueError("候选产物摘要已变化")
        if stage == "analyze":
            items, states = production.read_publication_draft(candidates, path, self.day.isoformat())
            summary = analysis_summary(path, states)
            self.checked_items = items
            return sha, summary

        analysis = self._path(self.active["analyze"])
        if file_sha(analysis) != self.active["analyze"]["sha256"]:
            raise ValueError("整理产物摘要已变化")
        self.result = production.read_publication_draft(candidates, analysis, self.day.isoformat())
        manifest = read_json(path.read_bytes(), "草稿校验证据")
        timing = diagnostic_fields({"elapsed_seconds": manifest.pop("elapsed_seconds", None)})
        version = manifest.pop("version", None)
        if manifest != self._verification() or (version is not None and (type(version) is not int or version < 1)):
            raise ValueError("草稿校验证据与期次、窗口或输入不一致")
        summary = {"sections": manifest["sections"], **timing}
        if version is not None:
            self.validated_version = version
            summary["version"] = version
        return sha, summary

    def _verification(self) -> dict:
        window = Window.for_date(self.day)
        return {
            "edition_date": self.day.isoformat(),
            "window_start_utc": utc_text(window.start),
            "window_end_utc": utc_text(window.end),
            "candidates_sha256": self.active["collect"]["sha256"],
            "analysis_sha256": self.active["analyze"]["sha256"],
            "sections": section_summary(self.result[1]),
        }
