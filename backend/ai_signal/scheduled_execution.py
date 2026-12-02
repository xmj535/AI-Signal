import sqlite3
from dataclasses import dataclass
from datetime import date
from typing import Literal
from uuid import uuid4

from .runtime_settings import RuntimeSettings
from .brief import Window, utc_text
from .automatic_stages import automatic_directory
from .draft_workflow import ActionConflict
from .model_selection import InvalidModelConfiguration
from .production import verified_automatic_artifacts
from .publication_files import (
    PageMarker, PublicationBusy, backup_published, publication_locks,
)
from .publish import PublicationFailure, current_publication, mark_snapshot_status, publication_error_code, run_publication
from .scheduled_publication import ScheduledPublication, ScheduledTrigger
from .task_records import TaskRecords
from .storage import latest_issue_deletion, pending_public_deletion


@dataclass(frozen=True)
class ScheduledAttempt:
    scheduled_at_utc: str
    version: int
    kind: str
    status: str
    started_at_utc: str | None
    finished_at_utc: str | None
    published_at_utc: str | None
    backup_status: str | None
    failure_stage: str | None
    reason: str | None
    restore_hold: int
    retry_of_version: int | None


@dataclass(frozen=True)
class ScheduledRun:
    trigger: ScheduledTrigger
    attempts: tuple[ScheduledAttempt, ...]
    retry_kind: str | None
    restore_hold: bool
    edition_published_at_utc: str | None
    edition_backup_status: str | None
    snapshot_exists: bool
    restore_action_id: str | None
    has_issue: bool
    edition_deleted: bool = False

    @property
    def version(self) -> int:
        return self.attempts[-1].version if self.attempts else 0

    @property
    def status(self) -> str:
        return self.attempts[-1].status if self.attempts else self.trigger.status


ATTEMPTS = "SELECT * FROM scheduled_publication_attempts WHERE scheduled_at_utc = ? ORDER BY version"
PENDING = """
    SELECT trigger.scheduled_at_utc FROM scheduled_publications AS trigger
    JOIN production_tasks AS task USING (edition_date)
    LEFT JOIN scheduled_publication_attempts AS attempt
      ON attempt.scheduled_at_utc = trigger.scheduled_at_utc
      AND attempt.version = (SELECT MAX(version) FROM scheduled_publication_attempts
                             WHERE scheduled_at_utc = trigger.scheduled_at_utc)
    WHERE trigger.status = 'claimed' AND task.restore_hold = 0
      AND NOT EXISTS (SELECT 1 FROM issue_deletions AS deletion WHERE deletion.edition_date = trigger.edition_date)
      AND (attempt.version IS NULL OR (attempt.restore_hold = 0 AND attempt.status IN ('queued', 'running')))
    ORDER BY (attempt.status = 'queued') ASC NULLS FIRST, trigger.scheduled_at_utc LIMIT 1
"""
BACKUP_ERRORS = (OSError, ValueError, sqlite3.Error)


class ScheduledExecution(ScheduledPublication):
    """Run accepted schedule work and reconcile interrupted executions under publication locks."""

    def _state(self, db):
        try:
            return self.workflow.publication_state(db)
        except ActionConflict:
            return None

    @staticmethod
    def _current(state, day):
        return state and state.marker and state.latest_date == day == state.marker.edition_date

    @staticmethod
    def _recorded(db, day):
        row = db.execute("SELECT published_at_utc FROM editions WHERE edition_date = ?", (day,)).fetchone()
        return row[0] if row else None

    def _view(self, db, trigger, state) -> ScheduledRun:
        attempts = tuple(
            ScheduledAttempt(**{key: row[key] for key in row.keys() if key != "publication_token"})
            for row in db.execute(ATTEMPTS, (trigger.scheduled_at_utc,))
        )
        latest = attempts[-1] if attempts else None
        deletion = latest_issue_deletion(db, trigger.edition_date)
        swapping = pending_public_deletion(db) if deletion else None
        if deletion and (swapping is None or swapping["id"] != deletion["id"]):
            return ScheduledRun(trigger, attempts, None, False, None, None, False, None, False, True)
        task = TaskRecords(db, trigger.edition_date).task()
        held = bool(trigger.claimed_at_utc and ((latest and latest.restore_hold) or (task and task["restore_hold"])))
        recorded = self._recorded(db, trigger.edition_date)
        published = state.published_at(trigger.edition_date, recorded) if state else recorded
        backup = task["automatic_backup"] if published and task else None
        current = self._current(state, trigger.edition_date)
        marker = state.marker if current else PageMarker(trigger.edition_date, published)
        snapshot_exists = bool(published and state and self.workflow.publication_snapshot(db, marker, current=current))
        if current and backup == "complete" and not snapshot_exists:
            backup = "failed"
        retry = None
        if state and task and task["initiated_by"] == "automatic" and trigger.status == "claimed":
            failed = latest and latest.status in ("failed", "interrupted")
            if self._current(state, trigger.edition_date) and backup != "complete":
                if failed or held or (latest and latest.status == "published" and not snapshot_exists):
                    retry = "backup"
            elif not published and state.allows_production(trigger.edition_date) and (failed or held):
                retry = "production"
        restore = db.execute(
            """SELECT action_id FROM scheduled_restore_actions
               WHERE scheduled_at_utc = ? AND version = ? AND accepted_version IS NULL AND superseded = 0""",
            (trigger.scheduled_at_utc, latest.version if latest else 0),
        ).fetchone() if held and retry else None
        return ScheduledRun(trigger, attempts, retry, held, published, backup, snapshot_exists,
                            restore[0] if restore else None, bool(task or published))

    def get_run(self, scheduled_at_utc: str) -> ScheduledRun:
        with self.workflow.read_database() as db:
            return self._view(db, self._trigger(db, scheduled_at_utc), self._state(db))

    def run_history(self) -> list[ScheduledRun]:
        with self.workflow.read_database() as db:
            state = self._state(db)
            return [self._view(db, ScheduledTrigger(**row), state) for row in db.execute(
                "SELECT * FROM scheduled_publications ORDER BY scheduled_at_utc DESC"
            )]

    def submit_retry(self, scheduled_at_utc: str, version: int, *, action: Literal["retry", "restore"],
                     action_id: str | None = None) -> int:
        """Accept one explicit action and return the attempt version claimed by the worker."""
        if type(version) is not int or version < 0:
            raise ActionConflict("定时尝试版本无效")
        if action == "restore":
            if not isinstance(action_id, str) or not action_id:
                raise ActionConflict("恢复确认标识无效")
        elif action != "retry" or action_id is not None or version == 0:
            raise ActionConflict("定时重试操作无效")
        with self.workflow._write_database() as db, db:
            db.execute("BEGIN IMMEDIATE")
            if pending_public_deletion(db):
                raise ActionConflict("公开首页更新待恢复，请在期次列表查看或重试。")
            if latest_issue_deletion(db, self._trigger(db, scheduled_at_utc).edition_date):
                raise ActionConflict("该定时触发对应的期次已删除。")
            if action == "restore":
                return self._confirm_restore(db, scheduled_at_utc, version, action_id)
            run = self._view(db, self._trigger(db, scheduled_at_utc), self._state(db))
            if run.restore_hold:
                raise ActionConflict("请先确认恢复定时任务")
            if run.version == version + 1:
                return run.version
            if run.version != version or run.retry_kind is None:
                raise ActionConflict("定时尝试已变更或当前不可重试")
            return self._enqueue_retry(db, run)

    def _confirm_restore(self, db, key: str, version: int, action_id: str) -> int:
        receipt = db.execute(
            """SELECT accepted_version FROM scheduled_restore_actions
               WHERE action_id = ? AND scheduled_at_utc = ? AND version = ? AND superseded = 0""",
            (action_id, key, version),
        ).fetchone()
        if receipt is None:
            raise ActionConflict("恢复确认已变更或无效")
        if receipt[0] is not None:
            return receipt[0]

        run = self._view(db, self._trigger(db, key), self._state(db))
        if run.restore_action_id != action_id:
            raise ActionConflict("恢复确认已变更或当前不可恢复")
        accepted = version
        records = TaskRecords(db, run.trigger.edition_date)
        if run.status == "queued" and run.attempts[-1].kind == run.retry_kind:
            db.execute("UPDATE scheduled_publication_attempts SET restore_hold = 0 "
                       "WHERE scheduled_at_utc = ? AND version = ?", (key, version))
            if run.retry_kind == "production":
                records.clear_automatic_validation()
        else:
            if run.status in ("running", "queued"):
                self._finish(db, key, version, "interrupted", reason="snapshot_paused")
            accepted = self._enqueue_retry(db, run)
        records.release_snapshot_hold()
        db.execute("UPDATE scheduled_restore_actions SET accepted_version = ? WHERE action_id = ?",
                   (accepted, action_id))
        return accepted

    @staticmethod
    def _enqueue_retry(db, run: ScheduledRun) -> int:
        version = run.version + 1
        db.execute(
            """INSERT INTO scheduled_publication_attempts
                   (scheduled_at_utc, version, kind, status, retry_of_version)
               VALUES (?, ?, ?, 'queued', ?)""",
            (run.trigger.scheduled_at_utc, version, run.retry_kind, run.version),
        )
        if run.retry_kind == "production":
            TaskRecords(db, run.trigger.edition_date).clear_automatic_validation()
        return version

    def process_next(self) -> bool:
        with self.workflow.read_database() as db:
            swapping = pending_public_deletion(db)
        if swapping:
            with publication_locks(self.workflow.db_path, self.workflow.output, self.workflow.staging):
                with self.workflow._write_database() as db:
                    return bool(self.workflow.recover_public_deletion(db))
        trigger = self.poll()
        with self.workflow.read_database() as db:
            pending = db.execute(PENDING).fetchone()
        if pending:
            workflow = self.workflow
            try:
                with publication_locks(workflow.db_path, workflow.output, workflow.staging):
                    with workflow._write_database() as db:
                        if workflow.recover_public_deletion(db):
                            return True
                        if db.execute(PENDING).fetchone() != pending:
                            return False
                        self._resume(db, self._trigger(db, pending[0]))
            except PublicationBusy:
                return False
            return True
        if trigger is None or trigger.status != "waiting":
            return False
        with self.claim(trigger.scheduled_at_utc) as result:
            if not result.newly_claimed:
                return False
            with self.workflow._write_database() as db:
                self._execute(db, result.trigger, 1, "production", first=True)
        return True

    def _resume(self, db, trigger):
        latest = db.execute(ATTEMPTS, (trigger.scheduled_at_utc,)).fetchall()
        if latest and latest[-1]["status"] == "queued":
            attempt = latest[-1]
            self._execute(db, trigger, attempt["version"], attempt["kind"])
            return
        version = latest[-1]["version"] if latest else 1
        if not latest:
            with db:
                db.execute(
                    """INSERT INTO scheduled_publication_attempts (scheduled_at_utc, version, kind, status)
                       VALUES (?, 1, 'production', 'running')""", (trigger.scheduled_at_utc,),
                )
        self._settle(db, trigger, version, recover=True)

    def _execute(self, db, trigger, version, kind, *, first=False):
        day, key = trigger.edition_date, trigger.scheduled_at_utc
        edition = date.fromisoformat(day)
        state = self._state(db)
        reusable = self._reusable(db, edition) if not first and kind == "production" and state and state.allows_production(day) else None
        records = TaskRecords(db, day, clock=lambda: utc_text(self.clock()))
        invalid_model = trigger.reason if first else None
        publication_token = uuid4().hex if kind == "production" else None
        with db:
            db.execute("BEGIN IMMEDIATE")
            if first:
                db.execute(
                    """INSERT INTO scheduled_publication_attempts (scheduled_at_utc, version, kind, status)
                       VALUES (?, ?, ?, 'queued')""", (key, version, kind),
                )
            db.execute("UPDATE scheduled_publication_attempts "
                       "SET status = 'running', started_at_utc = ?, publication_token = ? "
                       "WHERE scheduled_at_utc = ? AND version = ?", (utc_text(self.clock()), publication_token, key, version))
            task = records.task()
            if state is None:
                self._finish(db, key, version, "failed", stage="check", reason="publication_unverified")
                return
            if task is None or task["initiated_by"] != "automatic":
                self._finish(db, key, version, "skipped", stage="check", reason="ownership_changed")
                return
            if kind == "production" and not state.allows_production(day):
                published = state.published_at(day, self._recorded(db, day))
                self._finish(db, key, version, "skipped", stage="check", published=published,
                             reason="already_published" if published else "newer_published")
                return
            if kind == "production":
                try:
                    if reusable is not None and "analyze" not in reusable:
                        records.model_for_request(refresh=True)
                except InvalidModelConfiguration as error:
                    invalid_model = error.code
                if invalid_model:
                    records.update_automatic("failed", stage="check", error=invalid_model)
                    self._finish(db, key, version, "failed", stage="check", reason=invalid_model)
                    return
                records.interrupt_automatic_stages()
                records.update_automatic("running", stage="check")
        if kind == "backup":
            self._settle(db, trigger, version, recover=True)
            return
        failure = None
        workflow = self.workflow
        try:
            run_publication(db, day, Window.for_date(edition), workflow.db_path.parent, workflow.output,
                            workflow.staging, automatic=True, scheduled_token=publication_token, reusable=reusable,
                            clock=self.clock, settings=RuntimeSettings(workflow.db_path))
        except PublicationFailure as error:
            failure = error
        self._settle(db, trigger, version, failure=failure)

    def _reusable(self, db, edition) -> set[str]:
        day = edition.isoformat()
        if db.execute("SELECT 1 FROM editions WHERE edition_date = ?", (day,)).fetchone():
            return {"collect", "analyze"}
        root = automatic_directory(db, self.workflow.db_path, day)
        return verified_automatic_artifacts(edition, root)

    def _settle(self, db, trigger, version, *, recover=False, failure=None):
        day, key = trigger.edition_date, trigger.scheduled_at_utc
        workflow = self.workflow
        records = TaskRecords(db, day, clock=lambda: utc_text(self.clock()))
        task = records.task()
        state = self._state(db)
        attempt = db.execute(
            "SELECT kind, publication_token, published_at_utc, backup_status FROM scheduled_publication_attempts "
            "WHERE scheduled_at_utc = ? AND version = ?", (key, version),
        ).fetchone()
        current = self._current(state, day)
        token = attempt["publication_token"]
        owns_current = current and token is not None and token == state.marker.scheduled_token
        backup_only = attempt["kind"] == "backup"
        if current and (owns_current or backup_only):
            # This can write only the time from the existing, verified homepage.
            current_publication(db, workflow.output)
        published = self._recorded(db, day)
        edition_published = state.published_at(day, published) if state else published
        stage = failure.stage if failure else (task["automatic_stage"] if task else None)
        reason = publication_error_code(failure.__cause__) if failure else None
        owns_publication = owns_current or (token is not None and attempt["published_at_utc"] == published)
        if published and state and (owns_publication or backup_only):
            marker = state.marker if current else PageMarker(day, published)
            root = workflow.db_path.parent / "backups"
            historical = state.latest_date and state.latest_date > day
            if historical and attempt["backup_status"] == "complete":
                backup, stage, reason = "complete", None, None
            else:
                try:
                    if recover and current and not workflow.publication_snapshot(db, marker, current=True):
                        backup_published(db, workflow.output, root, marker)
                    if not workflow.publication_snapshot(db, marker, current=current):
                        raise ValueError("备份与正式记录不一致")
                except BACKUP_ERRORS:
                    backup, stage, reason = "failed", "backup", "backup_failed"
                else:
                    backup, stage, reason = "complete", None, None
            if task and (task["automatic_status"] != "published" or task["automatic_backup"] != backup):
                mark_snapshot_status(db, marker, backup)
            if backup_only and backup == "complete" and attempt["backup_status"] != "complete":
                with db:
                    db.execute("UPDATE scheduled_publication_attempts SET published_at_utc = ?, backup_status = 'complete' "
                               "WHERE scheduled_at_utc = ? AND version = ?", (published, key, version))
            with db:
                self._finish(db, key, version, "published", published=published, backup=backup, stage=stage, reason=reason)
            return
        if trigger.reason and not (task and task["requested_model"]) and not failure:
            status, stage, reason = "failed", "check", trigger.reason
        elif failure:
            status = "failed"
        else:
            status = "interrupted"
            reason = "publication_unverified" if state is None else (
                "newer_published" if not edition_published and not state.allows_production(day) else "incomplete_attempt"
            )
        with db:
            if recover and token and task and task["initiated_by"] == "automatic":
                records.interrupt_automatic_stages(token)
            if task and task["initiated_by"] == "automatic" and not edition_published:
                records.update_automatic(status, stage=stage or "check", error=reason)
            self._finish(db, key, version, status, stage=stage, reason=reason)

    def _finish(self, db, key, version, status, *, published=None, backup=None, stage=None, reason=None):
        db.execute(
            """UPDATE scheduled_publication_attempts
               SET status = ?, finished_at_utc = ?, published_at_utc = ?, backup_status = ?,
                   failure_stage = ?, reason = ?, restore_hold = 0
               WHERE scheduled_at_utc = ? AND version = ?""",
            (status, utc_text(self.clock()), published, backup, stage, reason, key, version),
        )
