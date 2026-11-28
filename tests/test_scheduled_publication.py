import io
import os
import sqlite3
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, redirect_stdout
from datetime import date, datetime
from pathlib import Path
from shutil import copyfile
from tempfile import TemporaryDirectory
from threading import Barrier
from unittest.mock import patch

from ai_signal.brief import BEIJING
from ai_signal.draft_workflow import ActionConflict
from ai_signal.publication_files import PublicationBusy, backup_published, publication_lock, read_marker, verify_snapshot
from ai_signal.publish import publish
from ai_signal.scheduled_publication import ScheduledPublication
from test_publish import make_candidates, make_draft


def beijing(stamp):
    return datetime.fromisoformat(stamp).replace(tzinfo=BEIJING)


class PublicationClock(datetime):
    @classmethod
    def now(cls, tz=None):
        fixed = beijing("2026-11-24T12:00")
        return fixed.replace(tzinfo=None) if tz is None else fixed.astimezone(tz)


class ScheduledPublicationTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.db_path = self.root / "live.sqlite3"
        self.output = self.root / "public" / "index.html"
        self.now = beijing("2026-11-19T10:00")
        self.schedule = self.open()
        self.workflow = self.schedule.workflow
        for module in ("draft_workflow", "publish", "task_records"):
            self.enterContext(patch(f"ai_signal.{module}.datetime", PublicationClock))
        self.collect = self.enterContext(patch("ai_signal.production.collect", side_effect=make_candidates))
        self.analyze = self.enterContext(patch("ai_signal.production.analyze", side_effect=make_draft))
        self.enterContext(redirect_stdout(io.StringIO()))

    def open(self, db_path=None, output=None):
        service = ScheduledPublication(db_path or self.db_path, output or self.output, clock=lambda: self.now)
        service.initialize_storage()
        return service

    def set_time(self, stamp):
        self.now = beijing(stamp)

    def due(self, at="08:15"):
        self.schedule.save_schedule(True, at)
        self.set_time(f"2026-11-20T{at}")
        return self.schedule.poll()

    def claim(self, trigger):
        with self.schedule.claim(trigger.scheduled_at_utc) as result:
            return result

    def rows(self, query):
        with self.workflow.read_database() as db:
            return [tuple(row) for row in db.execute(query)]

    def test_cutoff_and_delayed_claim_use_the_original_scheduled_time(self):
        for at, edition in (("07:59", "2026-11-19"), ("08:00", "2026-11-20"), ("08:01", "2026-11-20")):
            with self.subTest(at=at):
                self.set_time("2026-11-19T10:00")
                self.schedule.save_schedule(True, at)
                self.set_time("2026-11-20T08:05")
                trigger = self.schedule.poll()
                self.assertEqual((trigger.edition_date, trigger.status), (edition, "waiting"))
        self.set_time("2026-11-21T07:20")
        self.schedule.save_schedule(True, "07:59")
        self.set_time("2026-11-21T07:59")
        waiting = self.schedule.poll()
        self.assertEqual(waiting.scheduled_at_utc, "2026-11-20T23:59:00Z")
        self.set_time("2026-11-21T09:00")
        claimed = self.claim(waiting)
        self.assertTrue(claimed.newly_claimed)
        self.assertEqual((claimed.trigger.edition_date, claimed.trigger.claimed_at_utc),
                         ("2026-11-20", "2026-11-21T01:00:00Z"))
        self.collect.assert_not_called()
        self.analyze.assert_not_called()
        self.assertFalse(self.output.exists())

    def test_save_enable_disable_validation_and_noop(self):
        default = self.schedule.get_schedule()
        self.assertEqual((default.enabled, default.local_time, default.next_run(self.now)), (False, "08:15", None))
        self.assertIsNone(self.schedule.poll())
        self.set_time("2026-11-20T08:15")
        saved = self.schedule.save_schedule(True, "08:15")
        self.assertEqual(saved.next_run(self.now), beijing("2026-11-21T08:15"))
        self.assertIsNone(self.schedule.poll())
        self.set_time("2026-11-21T08:16")
        self.assertEqual(self.schedule.save_schedule(True, "08:15"), saved)
        waiting = self.schedule.poll()
        for bad in ("8:15", "08:60", "24:00", " 08:15", "０８:１５", None):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.schedule.save_schedule(False, bad)
        self.assertEqual(self.schedule.get_schedule(), saved)
        changed = self.schedule.save_schedule(True, "08:17")
        self.assertEqual(changed.next_run(self.now), beijing("2026-11-21T08:17"))
        self.assertEqual(self.claim(waiting).trigger.reason, "schedule_changed")
        self.set_time("2026-11-21T08:17")
        waiting = self.schedule.poll()
        self.schedule.save_schedule(False, "08:17")
        self.assertEqual(self.claim(waiting).trigger.reason, "schedule_changed")
        self.assertIsNone(self.schedule.poll())
        self.assertFalse(self.rows("SELECT * FROM production_tasks"))

    def test_missed_day_is_recorded_once_and_today_can_be_claimed_on_restart(self):
        self.schedule.save_schedule(True, "08:15")
        self.set_time("2026-11-23T12:00")
        self.schedule = self.open()
        today = self.schedule.poll()
        self.assertEqual([(row.edition_date, row.status, row.reason) for row in self.schedule.history()],
                         [("2026-11-23", "waiting", None), ("2026-11-22", "expired", "day_elapsed")])
        self.assertTrue(self.claim(today).newly_claimed)
        self.schedule = self.open()
        self.assertEqual(self.schedule.poll().status, "claimed")
        self.assertFalse(self.claim(today).newly_claimed)

    def test_waiting_trigger_expires_at_local_midnight_even_without_poll(self):
        waiting = self.due()
        self.set_time("2026-11-21T00:00")
        expired = self.claim(waiting)
        self.assertEqual((expired.trigger.status, expired.trigger.reason), ("expired", "day_elapsed"))
        self.assertIsNone(self.schedule.poll())
        self.assertEqual(len(self.schedule.history()), 1)

    def test_edit_after_midnight_preserves_reason_for_waiting_trigger(self):
        waiting = self.due()
        self.set_time("2026-11-21T00:00")
        self.schedule.save_schedule(True, "08:16")
        self.assertEqual(self.claim(waiting).trigger.reason, "day_elapsed")

    def test_two_claimants_and_changed_time_cannot_claim_same_issue_twice(self):
        self.workflow.set_default_model("deepseek-v4-pro")
        waiting = self.due()
        barrier = Barrier(2)

        def claim():
            barrier.wait(5)
            return self.claim(waiting)

        with ThreadPoolExecutor(max_workers=2) as executor:
            futures = [executor.submit(claim) for _ in range(2)]
            results = [future.result(timeout=10) for future in futures]
        self.assertEqual(sum(result.newly_claimed for result in results), 1)
        self.assertEqual(self.rows("SELECT initiated_by, requested_model FROM production_tasks"),
                         [("automatic", "deepseek-v4-pro")])
        self.schedule.save_schedule(True, "07:30")
        self.set_time("2026-11-21T07:30")
        duplicate = self.claim(self.schedule.poll()).trigger
        self.assertEqual((duplicate.edition_date, duplicate.status, duplicate.reason),
                         (waiting.edition_date, "skipped", "already_scheduled"))
        self.assertEqual(len(self.rows("SELECT * FROM production_tasks")), 1)

    def test_manual_registration_after_waiting_preserves_approved_draft(self):
        waiting = self.due()
        day = date.fromisoformat(waiting.edition_date)
        self.workflow.submit_action(day, "start")
        self.assertTrue(self.workflow.process_next())
        self.workflow.submit_publication(day, 1)
        task = self.workflow.get_task(day)
        approvals = self.rows("SELECT * FROM publication_approvals")
        attempts = self.rows("SELECT * FROM production_attempts")
        result = self.claim(waiting)
        self.assertEqual((result.trigger.status, result.trigger.reason), ("skipped", "manual_task"))
        self.assertEqual(self.workflow.get_task(day), task)
        self.assertEqual(self.rows("SELECT * FROM publication_approvals"), approvals)
        self.assertEqual(self.rows("SELECT * FROM production_attempts"), attempts)
        self.assertTrue(self.workflow.process_next())
        self.assertEqual(read_marker(self.output).edition_date, waiting.edition_date)

    def test_schedule_first_blocks_new_manual_and_cli_reuses_same_task_and_model(self):
        waiting = self.due()
        day = date.fromisoformat(waiting.edition_date)
        self.workflow.set_default_model("deepseek-v4-pro")
        with self.schedule.claim(waiting.scheduled_at_utc) as result:
            self.assertTrue(result.newly_claimed)
            with self.assertRaises(PublicationBusy):
                publish(day, self.db_path, self.output)
            self.workflow.submit_action(day, "start")
        with self.assertRaises(ActionConflict):
            self.workflow.submit_action(day, "retry")
        self.assertFalse(self.workflow.process_next())
        self.workflow.set_default_model("deepseek-flash")
        publish(day, self.db_path, self.output)
        self.assertEqual(self.analyze.call_args.kwargs["model"], "deepseek-v4-pro")
        self.assertEqual(self.rows("SELECT initiated_by FROM production_tasks"), [("automatic",)])
        self.assertEqual(read_marker(self.output).edition_date, waiting.edition_date)

    def test_cli_first_keeps_failed_automatic_owner_and_retry(self):
        waiting = self.due()
        day = date.fromisoformat(waiting.edition_date)
        with patch("ai_signal.production.collect", side_effect=ValueError("fixture collection failure")):
            with self.assertRaisesRegex(ValueError, "collect"):
                publish(day, self.db_path, self.output)
        original = self.workflow.get_task(day)
        self.assertEqual(original["automatic_status"], "failed")
        self.assertEqual(self.claim(waiting).trigger.reason, "automatic_task")
        self.assertEqual(self.workflow.get_task(day), original)
        publish(day, self.db_path, self.output)
        self.assertEqual(read_marker(self.output).edition_date, waiting.edition_date)

    def test_earlier_unpublished_draft_does_not_block_new_issue(self):
        earlier = date(2026, 11, 19)
        self.workflow.submit_action(earlier, "start")
        self.assertTrue(self.workflow.process_next())
        draft = self.workflow.get_task(earlier)
        self.assertEqual(draft["status"], "ready_for_review")
        self.assertTrue(self.claim(self.due()).newly_claimed)
        self.assertEqual(self.workflow.get_task(earlier), draft)

    def test_each_lock_can_leave_waiting_and_recheck_changes_after_release(self):
        waiting = self.due()
        with publication_lock(self.workflow.staging / f".{self.output.name}.publish.lock"):
            self.assertEqual(self.claim(waiting).trigger.status, "waiting")
            self.assertFalse(self.rows("SELECT * FROM production_tasks"))
            self.schedule.save_schedule(True, "08:16")
        self.assertEqual(self.claim(waiting).trigger.reason, "schedule_changed")
        self.set_time("2026-11-20T08:16")
        waiting = self.schedule.poll()
        with publication_lock(self.db_path.with_name(f".{self.db_path.name}.publish.lock")):
            self.assertEqual(self.claim(waiting).trigger.status, "waiting")
            self.workflow.submit_action(date.fromisoformat(waiting.edition_date), "start")
        self.assertEqual(self.claim(waiting).trigger.reason, "manual_task")

    def test_publication_check_distinguishes_already_newer_and_unverifiable(self):
        waiting = self.due()
        self.output.parent.mkdir()
        self.output.write_text("invalid page", encoding="utf-8")
        deferred = self.claim(waiting)
        self.assertEqual((deferred.trigger.status, deferred.trigger.reason), ("waiting", "publication_unverified"))
        self.assertFalse(self.rows("SELECT * FROM production_tasks"))
        self.output.unlink()
        publish(date(2026, 11, 20), self.db_path, self.output)
        page = self.output.read_bytes()
        self.assertEqual(self.claim(waiting).trigger.reason, "already_published")
        self.assertEqual(self.output.read_bytes(), page)
        self.set_time("2026-11-21T08:20")
        waiting = self.schedule.poll()
        publish(date(2026, 11, 22), self.db_path, self.output)
        page = self.output.read_bytes()
        self.assertEqual(self.claim(waiting).trigger.reason, "newer_published")
        self.assertEqual(self.output.read_bytes(), page)

    def test_claim_transaction_rolls_back_task_and_trigger_together(self):
        waiting = self.due()
        with closing(sqlite3.connect(self.db_path)) as db, db:
            db.execute("CREATE TRIGGER fail_claim BEFORE UPDATE OF claimed_at_utc ON scheduled_publications "
                       "BEGIN SELECT RAISE(ABORT, 'fixture claim failure'); END")
        with self.assertRaises(sqlite3.IntegrityError):
            self.claim(waiting)
        self.assertEqual(self.schedule.poll(), waiting)
        self.assertFalse(self.rows("SELECT * FROM production_tasks"))
        with closing(sqlite3.connect(self.db_path)) as db, db:
            db.execute("DROP TRIGGER fail_claim")
        self.assertTrue(self.claim(waiting).newly_claimed)

    def test_invalid_default_model_records_safe_failure_without_reclaiming(self):
        waiting = self.due()
        with patch.dict(os.environ, {"DEEPSEEK_MODEL": "invalid/model", "DEEPSEEK_API_KEY": "fixture-key"}):
            result = self.claim(waiting)
        self.assertTrue(result.newly_claimed)
        self.assertEqual(result.trigger.reason, "deepseek_invalid_model_config")
        self.assertEqual(self.rows("SELECT automatic_status, error FROM production_tasks"),
                         [("failed", "deepseek_invalid_model_config")])
        self.assertFalse(self.claim(waiting).newly_claimed)
        self.collect.assert_not_called()
        self.analyze.assert_not_called()

    def test_old_database_migrates_and_snapshot_pauses_only_the_copy(self):
        self.workflow.set_default_model("deepseek-v4-pro")
        publish(date(2026, 11, 19), self.db_path, self.output)
        marker = read_marker(self.output)
        old_snapshot = self.root / "backups" / marker.edition_date
        with closing(sqlite3.connect(old_snapshot / "ai_signal.sqlite3")) as db:
            db.executescript("DROP TABLE scheduled_publications; DROP TABLE publication_schedule;")
        old = self.open(old_snapshot / "ai_signal.sqlite3", self.output)
        self.assertFalse(old.get_schedule().enabled)
        self.assertFalse(self.open(old_snapshot / "ai_signal.sqlite3", self.output).get_schedule().enabled)
        self.assertEqual(verify_snapshot(old_snapshot), marker)
        self.assertEqual(old.workflow.get_task(date(2026, 11, 19))["requested_model"], "deepseek-v4-pro")

        waiting = self.due()
        claimed = self.claim(waiting).trigger
        self.set_time("2026-11-21T08:15")
        waiting = self.schedule.poll()
        with self.workflow._write_database() as db:
            snapshot = backup_published(db, self.output, self.root / "isolation-backups", marker)
        self.assertEqual(verify_snapshot(snapshot), marker)
        restored = self.root / "restored"
        (restored / "public").mkdir(parents=True)
        copyfile(snapshot / "ai_signal.sqlite3", restored / "live.sqlite3")
        copyfile(snapshot / "index.html", restored / "public" / "index.html")
        copy = self.open(restored / "live.sqlite3", restored / "public" / "index.html")
        self.assertFalse(copy.get_schedule().enabled)
        self.assertEqual(copy.get_schedule().local_time, "08:15")
        self.assertIsNone(copy.poll())
        self.assertEqual(copy.history()[1], claimed)
        claimed_day = date.fromisoformat(claimed.edition_date)
        self.assertEqual(copy.workflow.get_task(claimed_day)["restore_hold"], 1)
        self.assertEqual((copy.history()[0].status, copy.history()[0].reason), ("expired", "snapshot_paused"))
        copy.save_schedule(True, "08:15")
        self.assertIsNone(copy.poll())
        self.set_time("2026-11-22T08:15")
        self.assertEqual(copy.poll().edition_date, "2026-11-22")
        live = self.open()
        self.assertTrue(live.get_schedule().enabled)
        self.assertEqual(live.workflow.get_task(claimed_day)["restore_hold"], 0)
        self.assertIn(waiting, live.history())
