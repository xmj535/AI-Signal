import re
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path

from .brief import BEIJING, latest_closed, utc_text
from .automatic_stages import automatic_directory
from .draft_workflow import ActionConflict, DraftWorkflow
from .model_selection import InvalidModelConfiguration
from .publication_files import PublicationBusy, publication_locks
from .publish import needs_automatic_analysis
from .storage import latest_issue_deletion
from .task_records import TaskRecords


def local_datetime(now: datetime) -> datetime:
    if now.utcoffset() is None:
        raise ValueError("定时时钟必须带时区")
    return now.astimezone(BEIJING)


@dataclass(frozen=True)
class DailySchedule:
    enabled: bool
    local_time: str
    effective_at_utc: str | None
    revision: int

    def on(self, day: date) -> datetime:
        return datetime.combine(day, time.fromisoformat(self.local_time), BEIJING)

    def next_run(self, now: datetime) -> datetime | None:
        if not self.enabled:
            return None
        after = max(local_datetime(now), datetime.fromisoformat(self.effective_at_utc).astimezone(BEIJING))
        today = self.on(after.date())
        return today if today > after else self.on(after.date() + timedelta(days=1))


@dataclass(frozen=True)
class ScheduledTrigger:
    scheduled_at_utc: str
    edition_date: str
    schedule_revision: int
    status: str
    claimed_at_utc: str | None
    reason: str | None


@dataclass(frozen=True)
class ClaimResult:
    trigger: ScheduledTrigger
    newly_claimed: bool = False


class ScheduledPublication:
    """Persist and claim daily publication triggers without running production."""

    def __init__(self, db_path: Path, output: Path, *, clock: Callable[[], datetime] | None = None):
        self.workflow = DraftWorkflow(db_path, output)
        self.clock = clock if clock is not None else lambda: datetime.now(UTC)

    def initialize_storage(self) -> None:
        self.workflow.initialize_storage()

    @staticmethod
    def _schedule(db) -> DailySchedule:
        enabled, local_time, effective, revision = db.execute(
            "SELECT enabled, local_time, effective_at_utc, revision FROM publication_schedule WHERE id = 1"
        ).fetchone()
        return DailySchedule(bool(enabled), local_time, effective, revision)

    def get_schedule(self) -> DailySchedule:
        with self.workflow.read_database() as db:
            return self._schedule(db)

    @staticmethod
    def _validate_settings(enabled: bool, local_time: str) -> None:
        if type(enabled) is not bool or not isinstance(local_time, str) or not re.fullmatch(
            r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", local_time
        ):
            raise ValueError("定时规则必须包含启用状态和北京时间 HH:mm")
    def preview_schedule(self, enabled: bool, local_time: str) -> datetime | None:
        self._validate_settings(enabled, local_time)
        schedule = self.get_schedule()
        now = local_datetime(self.clock())
        if (schedule.enabled, schedule.local_time) != (enabled, local_time):
            schedule = DailySchedule(enabled, local_time, utc_text(now), schedule.revision)
        return schedule.next_run(now)

    def save_schedule(self, enabled: bool, local_time: str) -> DailySchedule:
        self._validate_settings(enabled, local_time)
        with self.workflow._write_database() as db, db:
            db.execute("BEGIN IMMEDIATE")
            schedule = self._schedule(db)
            if (schedule.enabled, schedule.local_time) == (enabled, local_time):
                return schedule
            now = local_datetime(self.clock())
            self._expire_waiting(db, now.date())
            db.execute(
                """UPDATE publication_schedule SET enabled = ?, local_time = ?, effective_at_utc = ?,
                          revision = revision + 1 WHERE id = 1""", (enabled, local_time, utc_text(now)),
            )
            db.execute("UPDATE scheduled_publications SET status = 'expired', reason = 'schedule_changed' "
                       "WHERE status = 'waiting'")
            return self._schedule(db)

    def history(self) -> list[ScheduledTrigger]:
        with self.workflow.read_database() as db:
            return [ScheduledTrigger(**row) for row in db.execute(
                "SELECT * FROM scheduled_publications ORDER BY scheduled_at_utc DESC"
            )]

    @staticmethod
    def _trigger(db, scheduled_at_utc: str) -> ScheduledTrigger:
        row = db.execute("SELECT * FROM scheduled_publications WHERE scheduled_at_utc = ?",
                         (scheduled_at_utc,)).fetchone()
        if row is None:
            raise ValueError("找不到定时触发记录")
        return ScheduledTrigger(**row)

    @staticmethod
    def _expire_waiting(db, today: date) -> None:
        midnight = utc_text(datetime.combine(today, time.min, BEIJING))
        db.execute("UPDATE scheduled_publications SET status = 'expired', reason = 'day_elapsed' "
                   "WHERE status = 'waiting' AND scheduled_at_utc < ?", (midnight,))

    def poll(self) -> ScheduledTrigger | None:
        """Record the latest missed day and return today's trigger when it is due."""
        with self.workflow._write_database() as db, db:
            db.execute("BEGIN IMMEDIATE")
            now = local_datetime(self.clock())
            today = now.date()
            self._expire_waiting(db, today)
            schedule = self._schedule(db)
            if not schedule.enabled:
                return None
            for day in (today - timedelta(days=1), today):
                planned = schedule.on(day)
                stamp = utc_text(planned)
                if stamp <= schedule.effective_at_utc or planned > now:
                    continue
                same_day = day == today
                db.execute(
                    """INSERT INTO scheduled_publications
                           (scheduled_at_utc, edition_date, schedule_revision, status, reason)
                       VALUES (?, ?, ?, ?, ?) ON CONFLICT(scheduled_at_utc) DO NOTHING""",
                    (stamp, latest_closed(planned).isoformat(), schedule.revision,
                     "waiting" if same_day else "expired", None if same_day else "day_elapsed"),
                )
                if same_day:
                    return self._trigger(db, stamp)
            return None

    @contextmanager
    def claim(self, scheduled_at_utc: str) -> Iterator[ClaimResult]:
        """Yield a claim result with no SQLite transaction open.

        On a fresh claim the publication locks remain held for the caller's
        execution, until the context exits. Existing claims are never handed out again.
        """
        with self.workflow.read_database() as db:
            trigger = self._trigger(db, scheduled_at_utc)
        if trigger.status != "waiting":
            yield ClaimResult(trigger)
            return
        with ExitStack() as locks:
            workflow = self.workflow
            try:
                locks.enter_context(publication_locks(workflow.db_path, workflow.output, workflow.staging))
            except PublicationBusy:
                with workflow.read_database() as db:
                    trigger = self._trigger(db, scheduled_at_utc)
                yield ClaimResult(trigger)
                return
            with workflow._write_database() as db:
                workflow.recover_public_deletion(db)
                with db:
                    db.execute("BEGIN IMMEDIATE")
                    result = self._claim_locked(db, scheduled_at_utc)
            yield result

    def _claim_locked(self, db, scheduled_at_utc: str) -> ClaimResult:
        trigger = self._trigger(db, scheduled_at_utc)
        if trigger.status != "waiting":
            return ClaimResult(trigger)

        def record(status, reason=None, *, claimed_at=None):
            db.execute(
                "UPDATE scheduled_publications SET status = ?, reason = ?, claimed_at_utc = ? "
                "WHERE scheduled_at_utc = ?", (status, reason, claimed_at, scheduled_at_utc),
            )
            return ClaimResult(self._trigger(db, scheduled_at_utc), newly_claimed=status == "claimed")

        schedule = self._schedule(db)
        now = local_datetime(self.clock())
        planned = local_datetime(datetime.fromisoformat(scheduled_at_utc))
        if (not schedule.enabled or trigger.schedule_revision != schedule.revision
                or scheduled_at_utc <= schedule.effective_at_utc
                or planned != schedule.on(planned.date())
                or trigger.edition_date != latest_closed(planned).isoformat()):
            return record("expired", "schedule_changed")
        if planned.date() < now.date():
            return record("expired", "day_elapsed")
        if planned > now:
            return ClaimResult(trigger)

        try:
            publication = self.workflow.publication_state(db)
        except ActionConflict:
            return record("waiting", "publication_unverified")
        day = trigger.edition_date
        if latest_issue_deletion(db, day):
            return record("skipped", "edition_deleted")
        recorded = db.execute("SELECT published_at_utc FROM editions WHERE edition_date = ?", (day,)).fetchone()
        if publication.published_at(day, recorded[0] if recorded else None):
            return record("skipped", "already_published")
        if not publication.allows_production(day):
            return record("skipped", "newer_published")

        records = TaskRecords(db, day)
        task = records.task()
        if task is not None and task["initiated_by"] == "manual":
            return record("skipped", "manual_task")
        if db.execute("SELECT 1 FROM scheduled_publications WHERE edition_date = ? AND claimed_at_utc IS NOT NULL",
                      (day,)).fetchone():
            return record("skipped", "already_scheduled")
        if task is not None:
            return record("skipped", "automatic_task")

        records.create("automatic")
        reason = None
        try:
            if needs_automatic_analysis(db, automatic_directory(db, self.workflow.db_path, day), day):
                records.model_for_request()
        except InvalidModelConfiguration as error:
            reason = error.code
            records.update_automatic("failed", stage="check", error=reason)
        return record("claimed", reason, claimed_at=utc_text(now))
