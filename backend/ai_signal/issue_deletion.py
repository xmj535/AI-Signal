"""Delete one issue and recover an interrupted change to the public homepage."""
import hashlib
import json
import os
import re
import sqlite3
import stat
from dataclasses import dataclass
from os.path import lexists
from pathlib import Path
from time import time
from uuid import uuid4

from jinja2 import TemplateError

from .automatic_stages import owned_automatic_directory
from .file_output import write_text_atomically
from .publication_files import (
    PageEvidence, PageMarker, checked_page_marker, page_evidence, snapshot_directories, snapshot_evidence,
)
from .render import render_page
from .stage_summary import file_sha
from .storage import (
    deleted_publication, latest_issue_deletion, pending_public_deletion, published_editions, read_edition, read_published_history,
    read_section_status, remove_unpublished_issue,
)
from .task_records import TaskRecords, timestamp


class DeletionConflict(ValueError):
    pass


@dataclass(frozen=True)
class CleanupResult:
    complete: bool
    retained_legacy: bool
    public_updated: bool = False


@dataclass(frozen=True)
class PublishedDeletion:
    source: PageEvidence
    target: PageMarker
    replacement: PageMarker | None
    kind: str


def _historical_marker(db, root, day, published, *, current=None):
    evidence = {
        row[0] for row in db.execute("""SELECT publication_token FROM scheduled_publication_attempts
            JOIN scheduled_publications USING (scheduled_at_utc)
            WHERE edition_date = ? AND published_at_utc = ? AND publication_token IS NOT NULL""", (day, published))
    }
    for directory in snapshot_directories(root, day):
        snapshot = snapshot_evidence(directory)
        marker = snapshot.marker
        if marker.edition_date != day:
            raise ValueError("备份目录与首页期次不符")
        if marker.published_at == published:
            evidence.add(marker.scheduled_token)
    if current is not None:
        evidence.add(current.scheduled_token)
    if len(evidence) > 1:
        raise ValueError("定时发布标记冲突")
    return PageMarker(day, published, next(iter(evidence), None))


def _public_plan(db, output, private, day):
    evidence = page_evidence(output.read_bytes())
    dates = published_editions(db)
    current = evidence.marker
    if dates != evidence.publications or current.edition_date != max(dates):
        raise ValueError("公开首页与正式库中的发布记录不一致")
    root = private / "backups"
    # The current on-disk marker is authoritative, but a durable receipt cannot contradict it.
    _historical_marker(db, root, current.edition_date, current.published_at, current=current)
    target = current if day == current.edition_date else _historical_marker(db, root, day, dates[day])
    remaining = dates.keys() - {day}
    if not remaining:
        return PublishedDeletion(evidence, target, None, "last")
    if day != current.edition_date:
        return PublishedDeletion(evidence, target, current, "archive")
    fallback = max(remaining)
    return PublishedDeletion(evidence, target, _historical_marker(db, root, fallback, dates[fallback]), "latest")


def deletion_state(db, day, marker, *, output=None, private=None):
    records = TaskRecords(db, day)
    task = records.task()
    edition = db.execute("SELECT * FROM editions WHERE edition_date = ?", (day,)).fetchone()
    approvals = db.execute("SELECT * FROM publication_approvals WHERE edition_date = ? ORDER BY version",
                           (day,)).fetchall()
    attempts = records.attempts()
    previous = latest_issue_deletion(db, day)
    scheduled = () if previous else db.execute("""SELECT attempt.* FROM scheduled_publication_attempts AS attempt
        JOIN scheduled_publications AS trigger USING (scheduled_at_utc)
        WHERE trigger.edition_date = ? ORDER BY scheduled_at_utc, version""", (day,)).fetchall()
    published = edition["published_at_utc"] if edition else None
    if (not published and (marker and marker.edition_date == day
            or any(row["published_at_utc"] or row["status"] == "published" for row in (*approvals, *scheduled)))):
        return None, "该期已有公开发布记录，请完成发布对账后重新确认。", task, attempts, None
    if not task and not edition:
        return None, None, task, attempts, None

    terminal = {"ready_for_review", "failed", "interrupted"}
    if published:
        terminal.add("published")
    unsettled = (task and (task["restore_hold"] or task["pending_action"] or task["action_claimed"]
                           or task["automatic_backup"] in ("queued", "running", "failed")
                           or (task["automatic_status"] or task["status"]) not in terminal))
    if (unsettled or any(row["status"] == "running" for row in attempts)
            or any(row["status"] in ("queued", "running") or row["restore_hold"] for row in (*approvals, *scheduled))
            or any(row["backup_status"] in ("queued", "running", "failed") for row in approvals)
            or not previous and db.execute("""SELECT 1 FROM scheduled_restore_actions AS action
                      JOIN scheduled_publications AS trigger USING (scheduled_at_utc)
                      WHERE trigger.edition_date = ? AND action.accepted_version IS NULL AND action.superseded = 0""",
                          (day,)).fetchone()):
        return None, "待当前制作、发布、备份或恢复操作结束后再删除。", task, attempts, None

    snapshot = [dict(task) if task else None, dict(edition) if edition else None,
                *[dict(row) for row in (*approvals, *attempts, *scheduled)]]
    plan = None
    if published:
        try:
            if output is None or marker is None or published_editions(db).get(marker.edition_date) != marker.published_at:
                raise ValueError
            plan = _public_plan(db, output, private, day)
            snapshot.append([plan.source.sha256, plan.target.__dict__,
                             plan.replacement.__dict__ if plan.replacement else None])
        except (OSError, ValueError, KeyError, sqlite3.Error):
            return None, "无法核对公开首页或发布证据，请先核对正式库和快照。", task, attempts, None
    return hashlib.sha256(json.dumps(snapshot, sort_keys=True).encode()).hexdigest(), None, task, attempts, plan


def _checked_stat(root, relative):
    current = root
    for part in relative.parts:
        current = current / part
        try:
            info = current.lstat()
        except FileNotFoundError:
            return None
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
            raise DeletionConflict("私有产物路径包含链接，请先核对产物。")
        if current != root / relative and not stat.S_ISDIR(info.st_mode):
            raise DeletionConflict("私有产物路径不符合预期。")
    return info


def check_public_evidence(db, day, output, private):
    try:
        marker, _ = checked_page_marker(db, output)
        published = published_editions(db)
        if not marker and published or marker and published and marker.edition_date < max(published):
            raise ValueError
        if marker:
            visible = page_evidence(output.read_bytes()).publications
            if day in visible or visible != published | {marker.edition_date: marker.published_at}:
                raise ValueError
        backups = private / "backups"
        if _checked_stat(private, Path("backups")):
            if any(path.name.startswith(".pending-") for path in backups.iterdir()):
                raise ValueError
            for snapshot in snapshot_directories(backups):
                for name in ("index.html", "ai_signal.sqlite3"):
                    if not _checked_stat(private, Path("backups") / snapshot.name / name):
                        raise ValueError
                evidence = snapshot_evidence(snapshot)
                if day in evidence.publications:
                    deleted = deleted_publication(db, day, evidence.publications[day])
                    if deleted is None or (evidence.marker.edition_date == day
                                           and deleted["scheduled_token"] != evidence.marker.scheduled_token):
                        raise ValueError
    except (OSError, ValueError, KeyError, IndexError, TypeError, sqlite3.Error) as error:
        raise DeletionConflict("无法确认该期从未上线，请先核对公开首页、正式库和快照。") from error


def artifact_manifest(private, db_name, day, automatic, task, attempts):
    draft = Path("drafts") / db_name / day
    automatic_names = {"collect": "candidates.json", "analyze": "analysis.json"}
    automatic_task = task and task["initiated_by"] == "automatic"
    allowed_files = {}
    for row in attempts:
        path = Path(row["artifact_path"])
        if automatic_task:
            if (path.parent == automatic and path.name == automatic_names.get(row["stage"])
                    and (row["sha256"] is not None or row["status"] == "failed")):
                allowed_files.setdefault(path, set()).add(row["sha256"])
        elif (path.parent == Path(day) / row["stage"] and re.fullmatch(r"[1-9][0-9]*\.json", path.name)):
            allowed_files.setdefault(draft.parent / path, set())
    directories = {draft, automatic, *(draft / stage for stage in ("collect", "analyze", "validate"))}
    manifest = {}

    def record(relative):
        info = _checked_stat(private, relative)
        if info is None:
            return
        identity = [info.st_dev, info.st_ino, stat.S_ISDIR(info.st_mode)]
        if relative in directories and stat.S_ISDIR(info.st_mode):
            for entry in (private / relative).iterdir():
                record(relative / entry.name)
        elif relative in allowed_files and stat.S_ISREG(info.st_mode):
            if relative.is_relative_to(automatic):
                digests = allowed_files[relative] - {None}
                digest = file_sha(private / relative) if info.st_nlink == 1 else None
                if info.st_nlink != 1 or (digests and digest not in digests):
                    raise DeletionConflict("自动制作产物无法核对归属，请先检查私有产物。")
                # Failed validation may leave bytes without a stage digest.
                identity.append(digest)
        else:
            raise DeletionConflict("发现未登记的私有产物，请先核对归属。")
        manifest[relative.as_posix()] = identity

    try:
        record(draft)
        record(automatic)
    except OSError as error:
        raise DeletionConflict("无法检查私有产物，请核对目录权限。") from error
    return manifest


def accept_deletion(db, day, generation, confirmation, *, marker, output, staging, private, db_name, on_abandon):
    latest = latest_issue_deletion(db, day)
    fingerprint, reason, task, attempts, plan = deletion_state(db, day, marker, output=output, private=private)
    if not task and not fingerprint and not reason:
        if latest and latest["generation"] == generation and latest["confirmation"] == confirmation:
            return latest["id"]
        if latest:
            raise DeletionConflict("删除确认已失效，请刷新期次。")
        raise LookupError(day)
    current = latest["id"] if latest else ""
    if current != generation or not fingerprint or confirmation != fingerprint:
        raise DeletionConflict(reason or "期次状态已变更，请刷新后重新确认。")
    if plan is None:
        check_public_evidence(db, day, output, private)
    automatic = owned_automatic_directory(db, db_name, day)
    manifest = artifact_manifest(private, db_name, day, automatic, task, attempts)
    retained = lexists(private / "editions" / day)
    operation = uuid4().hex
    new_digest = _prepare_homepage(db, day, plan, output, staging, operation, on_abandon) if plan else None
    db.execute("""INSERT INTO issue_deletions (id, edition_date, generation, confirmation, created_at_utc,
                  status, artifacts_json, retained_legacy) VALUES (?, ?, ?, ?, ?, 'pending', ?, ?)""",
               (operation, day, generation, confirmation, timestamp(), json.dumps(manifest), retained))
    if plan:
        db.execute("""INSERT INTO published_issue_deletions
                      (id, published_at_utc, scheduled_token, old_sha256, new_sha256, output_path)
                      VALUES (?, ?, ?, ?, ?, ?)""",
                   (operation, plan.target.published_at, plan.target.scheduled_token,
                    plan.source.sha256, new_digest, str(output)))
    else:
        remove_unpublished_issue(db, day)
    return operation


def _journal_directory(staging, operation):
    if not re.fullmatch(r"[0-9a-f]{32}", operation):
        raise DeletionConflict("公开首页更新暂存路径异常。")
    directory = staging / f"deletion-{operation}"
    info = _checked_stat(staging.parent, directory.relative_to(staging.parent))
    if info is not None and not stat.S_ISDIR(info.st_mode):
        raise DeletionConflict("公开首页更新暂存路径异常。")
    return directory


def _prepare_homepage(db, day, plan, output, staging, operation, on_abandon):
    directory = _journal_directory(staging, operation)
    try:
        if plan.replacement is None:
            directory.mkdir(mode=0o700)
            on_abandon(_discard_unregistered_homepage, db, staging, operation, {})
            return None
        original = output.read_bytes()
        if hashlib.sha256(original).hexdigest() != plan.source.sha256:
            raise DeletionConflict("公开首页已变更，请刷新后重新确认。")
        marker = plan.replacement
        edition, items = read_edition(db, marker.edition_date)
        history = [entry for entry in read_published_history(db, marker.edition_date)
                   if entry[0]["edition_date"] != day]
        html = render_page(edition, items, published_at=marker.published_at, scheduled_token=marker.scheduled_token,
                           section_status=read_section_status(db, marker.edition_date), history=history)
        directory.mkdir(mode=0o700)
        on_abandon(_discard_unregistered_homepage, db, staging, operation, {"old.html": None, "next.html": None})
        _write_private(directory / "old.html", original)
        staged = directory / "next.html"
        write_text_atomically(staged, html)
        evidence = page_evidence(staged.read_bytes())
        if (not marker.matches_artifact(evidence.marker)
                or evidence.publications != {date: time for date, time in plan.source.publications.items() if date != day}):
            raise ValueError("待切换首页的发布证据不一致")
        return evidence.sha256
    except TemplateError as error:
        raise DeletionConflict("无法渲染公开首页，请修复模板后重新确认。") from error
    except (OSError, ValueError) as error:
        raise DeletionConflict("无法生成或校验私有暂存首页。") from error


def _discard_unregistered_homepage(db, staging, operation, files):
    try:
        if db.execute("SELECT 1 FROM published_issue_deletions WHERE id = ?", (operation,)).fetchone() is None:
            _remove_homepage_stage(staging, operation, files)
    except (OSError, sqlite3.Error) as error:
        raise DeletionConflict("无法清理或核对尚未完成登记的私有暂存，请检查权限和数据库。") from error


def _remove_homepage_stage(staging, operation, files):
    directory = _journal_directory(staging, operation)
    try:
        entries = list(directory.iterdir())
    except FileNotFoundError:
        return
    for entry in entries:
        if entry.name not in files:
            raise DeletionConflict("公开首页暂存目录含有未登记的文件。")
        info = entry.lstat()
        if info.st_nlink != 1 or not stat.S_ISREG(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
            raise DeletionConflict("公开首页暂存路径包含链接或非普通文件。")
        if files[entry.name] is not None and _page_digest(entry) != files[entry.name]:
            raise DeletionConflict("公开首页暂存文件与登记摘要不一致。")
    for entry in entries:
        entry.unlink(missing_ok=True)
    directory.rmdir()


def _write_private(path, content):
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as stream:
        stream.write(content)
        stream.flush()
        os.fsync(stream.fileno())


def _page_digest(path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
        raise DeletionConflict("公开首页更新路径包含链接或非普通文件。")
    return file_sha(path)


def resume_public_deletion(db, output, staging):
    """Run under the publication locks, before any other publication write."""
    pending = pending_public_deletion(db)
    if pending is None:
        return None
    operation, old, new = pending["id"], pending["old_sha256"], pending["new_sha256"]
    try:
        with db:
            db.execute("BEGIN IMMEDIATE")
            if Path(pending["output_path"]) != output:
                raise DeletionConflict("配置的正式首页路径与待处理记录不一致。")
            publications = published_editions(db)
            if publications.pop(pending["edition_date"], None) != pending["published_at_utc"]:
                raise DeletionConflict("正式库中的目标发布身份已变更。")
            if bool(publications) != bool(new):
                raise DeletionConflict("正式库的剩余期次与换页记录不一致。")
            directory = _journal_directory(staging, operation)
            removed = directory / "removed.html"
            visible = _page_digest(output)
            if visible == old:
                if new is None:
                    if _page_digest(removed) is not None:
                        raise DeletionConflict("撤下首页的暂存位置已存在文件。")
                    os.replace(output, removed)
                else:
                    staged = directory / "next.html"
                    if _page_digest(staged) != new or _page_digest(directory / "old.html") != old:
                        raise DeletionConflict("暂存首页与登记摘要不一致。")
                    if page_evidence(staged.read_bytes()).publications != publications:
                        raise DeletionConflict("暂存首页与正式库的剩余期次不一致。")
                    if os.name == "posix":
                        staged.chmod(0o644)
                    os.replace(staged, output)
            elif visible != new:
                raise DeletionConflict("当前首页与登记的旧、新摘要均不一致。")
            if new is None and _page_digest(removed) != old:
                raise DeletionConflict("首页缺失且没有匹配的私有撤下凭证。")
            if new is None and os.name == "posix":
                removed.chmod(0o600)
            if _page_digest(output) != new:
                raise DeletionConflict("换页后的首页与登记摘要不一致。")
            if new and page_evidence(output.read_bytes()).publications != publications:
                raise DeletionConflict("换页后的首页与正式库的剩余期次不一致。")
            remove_unpublished_issue(db, pending["edition_date"])
            db.execute("UPDATE published_issue_deletions SET committed = 1, error = NULL WHERE id = ?", (operation,))
    except (OSError, ValueError, sqlite3.Error) as error:
        reason = str(error) if isinstance(error, DeletionConflict) else "文件或数据库操作失败。"
        with db:
            db.execute("UPDATE published_issue_deletions SET error = ? WHERE id = ?", (reason, operation))
        raise DeletionConflict(f"公开首页更新待恢复。{reason}") from error
    return operation


def cleanup_locked(db, operation, db_path, output, staging):
    private = db_path.parent
    row = db.execute("SELECT * FROM issue_deletions WHERE id = ?", (operation,)).fetchone()
    retained = bool(row["retained_legacy"])
    swap = db.execute("SELECT * FROM published_issue_deletions WHERE id = ?", (operation,)).fetchone()
    if swap and not swap["committed"]:
        raise DeletionConflict("公开首页更新待恢复。")
    stage_pending = swap and not swap["staging_cleaned"] and Path(swap["output_path"]) == output
    if row["status"] == "complete" and not stage_pending:
        return CleanupResult(True, retained, bool(swap))
    # Manifests recorded by the first stage-one build may still name the shared directory.
    day = row["edition_date"]
    legacy = Path("editions") / day
    draft = Path("drafts") / db_path.name / day
    automatic = owned_automatic_directory(db, db_path.name, day)
    manifest = json.loads(row["artifacts_json"]) if row["status"] == "pending" else {}
    exclusive = {raw: expected for raw, expected in manifest.items() if not Path(raw).is_relative_to(legacy)}
    if exclusive != manifest:
        retained = retained or lexists(private / legacy)
        with db:
            db.execute("UPDATE issue_deletions SET artifacts_json = ?, retained_legacy = ? WHERE id = ?",
                       (json.dumps(exclusive), retained, operation))
    error = None
    try:
        if stage_pending:
            old, new = swap["old_sha256"], swap["new_sha256"]
            files = {"removed.html": old} if new is None else {"old.html": old, "next.html": new}
            _remove_homepage_stage(staging, operation, files)
            with db:
                db.execute("UPDATE published_issue_deletions SET staging_cleaned = 1 WHERE id = ?", (operation,))
        for raw, expected in exclusive.items():
            relative = Path(raw)
            if (relative.anchor or ".." in relative.parts
                    or not (relative.is_relative_to(draft) or relative.is_relative_to(automatic))):
                raise DeletionConflict("产物路径不符合预期。")
            info = _checked_stat(private, relative)
            if info is None:
                continue
            actual = [info.st_dev, info.st_ino, stat.S_ISDIR(info.st_mode)]
            if (actual != expected[:3] or (not expected[2] and not stat.S_ISREG(info.st_mode))
                    or (not expected[2] and relative.is_relative_to(automatic) and info.st_nlink != 1)):
                raise DeletionConflict("待清理产物发生变化。")
            target = private / relative
            if len(expected) == 4:
                digest = file_sha(target)
                checked = _checked_stat(private, relative)
                if (digest != expected[3] or checked is None or checked.st_nlink != 1
                        or [checked.st_dev, checked.st_ino] != expected[:2]):
                    raise DeletionConflict("待清理产物发生变化。")
            if expected[2]:
                target.rmdir()
            else:
                target.unlink()
    except DeletionConflict:
        error = "artifact_changed"
    except PermissionError:
        error = "permission"
    except OSError:
        error = "filesystem"
    with db:
        db.execute("UPDATE issue_deletions SET status = ?, error = ?, retry_at = ? WHERE id = ?",
                   (row["status"] if error else "complete", error, int(time()) + 30 if error else 0, operation))
    return CleanupResult(error is None, retained, bool(swap))
