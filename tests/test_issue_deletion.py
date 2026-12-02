import hashlib
import json
import re
import sqlite3
import subprocess
import sys
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from unittest.mock import patch

from jinja2 import TemplateError

from ai_signal.automatic_stages import automatic_directory, owned_automatic_directory
from ai_signal.draft_workflow import ActionConflict, DraftWorkflow
from ai_signal.issue_deletion import CleanupResult, DeletionConflict, deletion_state, remove_unpublished_issue
from ai_signal.production import verified_automatic_artifacts
from ai_signal.publication_files import PublicationBusy, read_marker, snapshot_evidence
from ai_signal.publish import PublicationFailure, publish, run_publication
from ai_signal.scheduled_execution import ScheduledExecution
from ai_signal.storage import latest_issue_deletion, pending_public_deletion, published_editions
from ai_signal.workbench import create_app
from test_publish import EARLIER, LATEST, make_candidates, make_draft


class IssueDeletionTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.workflow = DraftWorkflow(self.root / "private" / "brief.sqlite3", self.root / "public" / "index.html")
        self.app = create_app(self.workflow)
        self.client = self.app.test_client()
        self.day = str(LATEST)
        self.detail = f"/issues/{self.day}"
        self.url = self.detail + "/delete"
        for name, replacement in (("collect", make_candidates), ("analyze", make_draft)):
            fixture = patch(f"ai_signal.production.{name}", side_effect=replacement)
            fixture.start()
            self.addCleanup(fixture.stop)

    def proof(self):
        with self.workflow.read_database() as db:
            return deletion_state(db, self.day, self.workflow.publication_state(db).marker)[0]

    def token(self):
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 200)
        return re.search(rb'name="confirmation" value="([^"]+)"', response.data)[1].decode()

    def post(self, path, **fields):
        with self.client.session_transaction() as cookie:
            csrf = cookie["csrf"]
        return self.client.post(path, data={"csrf": csrf, **fields})

    def deletion(self):
        with self.workflow.read_database() as db:
            return dict(latest_issue_deletion(db, self.day))

    def confirmation_for(self, day):
        url = f"/issues/{day}/delete"
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        token = re.search(rb'name="confirmation" value="([^"]+)"', response.data)[1].decode()
        return url, token, response.get_data(as_text=True)

    def test_published_archive_fallback_last_and_republish_keep_snapshots(self):
        older = EARLIER - timedelta(days=1)
        for day in (older, EARLIER, LATEST):
            publish(day, self.workflow.db_path, self.workflow.output)
        old_marker = read_marker(self.workflow.output)
        backups = self.workflow.db_path.parent / "backups"
        snapshots = {p: p.read_bytes() for p in backups.glob("*/*") if p.is_file()}
        original = self.workflow.output.read_bytes()
        stale, old_token, html = self.confirmation_for(LATEST)
        self.assertIn(f"公开首页将显示 {EARLIER} 期", html)
        url, token, html = self.confirmation_for(EARLIER)
        self.assertIn("将从公开简报中移除本期", html)
        self.assertEqual(self.post(url, confirmation=token).status_code, 303)
        self.assertEqual(self.post(url, confirmation=token).status_code, 303)
        self.assertEqual(list(self.workflow.staging.glob("deletion-*")), [])
        self.assertTrue(read_marker(self.workflow.output).matches_artifact(old_marker))
        self.assertNotEqual(self.workflow.output.read_bytes(), original)
        self.assertEqual(self.post(stale, confirmation=old_token).status_code, 409)
        for suffix in ("", "/status", "/published"):
            self.assertEqual(self.client.get(f"/issues/{EARLIER}{suffix}").status_code, 404)
        latest = self.client.get(self.detail).get_data(as_text=True)
        self.assertIn("备份 待补", latest)
        publish(LATEST, self.workflow.db_path, self.workflow.output)
        self.assertEqual(len(tuple(backups.glob(f"{LATEST}-*"))), 1)
        url, token, html = self.confirmation_for(LATEST)
        self.assertIn(f"公开首页将显示 {older} 期", html)
        self.assertEqual(self.post(url, confirmation=token).status_code, 303)
        self.assertEqual(read_marker(self.workflow.output), snapshot_evidence(backups / str(older)).marker)
        self.assertEqual(list(self.workflow.staging.glob("deletion-*")), [])
        url, token, html = self.confirmation_for(older)
        self.assertIn("发布新一期前，公开首页将无法访问", html)
        self.assertEqual(self.post(url, confirmation=token).status_code, 303)
        self.assertFalse(self.workflow.output.exists())
        self.assertEqual(list(self.workflow.staging.glob("deletion-*")), [])
        self.assertIn("暂无期次记录", self.client.get("/").get_data(as_text=True))
        with self.workflow.read_database() as db:
            self.assertEqual(published_editions(db), {})
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])
        fixed = datetime.fromisoformat(old_marker.published_at)
        with patch("ai_signal.publish.datetime", wraps=datetime) as clock:
            clock.now.return_value = fixed
            publish(LATEST, self.workflow.db_path, self.workflow.output)
        self.assertNotEqual(read_marker(self.workflow.output).published_at, old_marker.published_at)
        self.assertEqual(len(tuple(backups.glob(f"{LATEST}-*"))), 2)
        self.assertEqual(self.post(stale, confirmation=old_token).status_code, 409)
        for path, content in snapshots.items():
            self.assertEqual(path.read_bytes(), content, path)

    def test_snapshot_old_publication_does_not_veto_current_unpublished_generation(self):
        publish(LATEST, self.workflow.db_path, self.workflow.output)
        url, first, _ = self.confirmation_for(LATEST)
        self.assertEqual(self.post(url, confirmation=first).status_code, 303)
        operation = self.deletion()["id"]
        self.assertEqual(self.post("/issues", date=self.day, generation=operation).status_code, 303)
        self.assertTrue(self.workflow.process_next())
        self.assertEqual(self.post(url, confirmation=first).status_code, 409)
        _, token, html = self.confirmation_for(LATEST)
        self.assertIn("将删除本期草稿", html)
        self.assertEqual(self.post(url, confirmation=token).status_code, 303)

    def test_published_deletion_recovers_after_install_before_sql_commit_in_new_process(self):
        publish(EARLIER, self.workflow.db_path, self.workflow.output)
        publish(LATEST, self.workflow.db_path, self.workflow.output)
        old = self.workflow.output.read_bytes()
        marker = read_marker(self.workflow.output)
        with self.workflow.read_database() as db:
            proof = deletion_state(db, str(EARLIER), marker, output=self.workflow.output,
                                   private=self.workflow.db_path.parent)[0]
        crash = """
import os
import sys
from datetime import date
from pathlib import Path
from unittest.mock import patch
from ai_signal.draft_workflow import DraftWorkflow
flow = DraftWorkflow(Path(sys.argv[1]), Path(sys.argv[2]))
with patch('ai_signal.issue_deletion.remove_unpublished_issue', side_effect=lambda *_: os._exit(23)):
    flow.delete_issue(date.fromisoformat(sys.argv[3]), '', sys.argv[4])
"""
        stopped = subprocess.run([sys.executable, "-c", crash, str(self.workflow.db_path), str(self.workflow.output),
                                  str(EARLIER), proof], capture_output=True, text=True, timeout=25)
        self.assertEqual(stopped.returncode, 23, stopped.stderr)
        with self.workflow.read_database() as db:
            pending = dict(pending_public_deletion(db))
            self.assertIn(str(EARLIER), published_editions(db))
        staged = self.workflow.staging / f"deletion-{pending['id']}"
        self.assertEqual((staged / "old.html").read_bytes(), old)
        self.assertEqual(hashlib.sha256(old).hexdigest(), pending["old_sha256"])
        self.assertEqual(hashlib.sha256(self.workflow.output.read_bytes()).hexdigest(), pending["new_sha256"])
        self.assertEqual(read_marker(self.workflow.output), marker)
        self.assertEqual(self.client.get("/").status_code, 409)
        self.assertIn("公开首页更新待恢复", self.client.get("/issues").get_data(as_text=True))
        self.assertEqual(self.post("/issues", date="2026-11-21").status_code, 409)
        with self.assertRaisesRegex(ActionConflict, "待恢复"):
            self.workflow.submit_publication(LATEST + timedelta(days=1), 1)
        code = """
import sys
from pathlib import Path
from ai_signal.draft_workflow import DraftWorkflow
flow = DraftWorkflow(Path(sys.argv[1]), Path(sys.argv[2]))
assert flow.process_next()
assert flow.process_next()
"""
        worker = subprocess.run([sys.executable, "-c", code, str(self.workflow.db_path), str(self.workflow.output)],
                                capture_output=True, text=True, timeout=25)
        self.assertEqual(worker.returncode, 0, worker.stderr)
        self.assertEqual(self.client.get(f"/issues/{EARLIER}").status_code, 404)
        self.assertEqual(hashlib.sha256(self.workflow.output.read_bytes()).hexdigest(), pending["new_sha256"])
        self.assertFalse(staged.exists())
        print(f"phase-2 process restart: old={pending['old_sha256']} new={pending['new_sha256']} "
              f"same marker={marker}, abrupt exit={stopped.returncode}, committed in a fresh process", flush=True)

    def test_can_delete_published_issue_with_no_production_task(self):
        legacy = self.workflow.db_path.parent / "editions" / self.day

        def publish_legacy(*args, **options):
            return run_publication(*args, **{**options, "automatic": False})

        with (patch("ai_signal.publish.automatic_directory", return_value=legacy),
              patch("ai_signal.publish.run_publication", side_effect=publish_legacy)):
            publish(LATEST, self.workflow.db_path, self.workflow.output)
        self.assertIsNone(self.workflow.get_task(LATEST))
        old_artifacts = {path: path.read_bytes() for path in legacy.iterdir()}
        url, token, _ = self.confirmation_for(LATEST)
        self.assertEqual(self.post(url, confirmation=token).status_code, 303)
        self.assertFalse(self.workflow.output.exists())
        self.assertEqual({path: path.read_bytes() for path in legacy.iterdir()}, old_artifacts)

    def test_manual_backup_retry_uses_updated_archive_when_homepage_marker_is_unchanged(self):
        publish(EARLIER, self.workflow.db_path, self.workflow.output)
        self.workflow.run_task(LATEST)
        self.workflow.submit_publication(LATEST, 1)
        self.assertTrue(self.workflow.process_next())
        marker = read_marker(self.workflow.output)
        backups = self.workflow.db_path.parent / "backups"
        saved = backups / self.day / "index.html"
        original = saved.read_bytes()
        url, token, _ = self.confirmation_for(EARLIER)
        self.assertEqual(self.post(url, confirmation=token).status_code, 303)
        self.assertTrue(read_marker(self.workflow.output).matches_artifact(marker))
        self.assertIn("重试备份", self.client.get(self.detail).get_data(as_text=True))
        self.workflow.submit_publication(LATEST, 1, retry=True)
        self.assertTrue(self.workflow.process_next())
        updated, = backups.glob(f"{self.day}-*")
        self.assertEqual((updated / "index.html").read_bytes(), self.workflow.output.read_bytes())
        self.assertEqual(saved.read_bytes(), original)
        self.assertIn("备份 已完成", self.client.get(self.detail).get_data(as_text=True))

    def test_staging_failure_and_last_homepage_absence_need_private_evidence(self):
        publish(LATEST, self.workflow.db_path, self.workflow.output)
        publish(LATEST + timedelta(days=1), self.workflow.db_path, self.workflow.output)
        newer = LATEST + timedelta(days=1)
        url, token, _ = self.confirmation_for(newer)
        original = self.workflow.output.read_bytes()
        with patch("ai_signal.issue_deletion.write_text_atomically", side_effect=PermissionError):
            self.assertEqual(self.post(url, confirmation=token).status_code, 409)
        self.assertEqual(list(self.workflow.staging.glob("deletion-*")), [])
        self.assertEqual(self.workflow.output.read_bytes(), original)
        with self.workflow.read_database() as db:
            self.assertIsNone(pending_public_deletion(db))
        self.assertEqual(self.post(url, confirmation=token).status_code, 303)
        url, token, _ = self.confirmation_for(LATEST)
        original = self.workflow.output.read_bytes()
        from os import replace

        def fail_swap(src, dst):
            if Path(src) == self.workflow.output:
                raise PermissionError
            return replace(src, dst)

        with patch("ai_signal.issue_deletion.os.replace", side_effect=fail_swap):
            self.assertEqual(self.post(url, confirmation=token).status_code, 409)
        self.assertEqual(self.workflow.output.read_bytes(), original)
        self.workflow.output.unlink()
        with self.assertRaisesRegex(ActionConflict, "私有撤下凭证"):
            self.workflow.process_next()
        self.workflow.output.write_bytes(b"external")
        with self.assertRaisesRegex(DeletionConflict, "旧、新摘要均不一致"):
            publish(LATEST, self.workflow.db_path, self.workflow.output, refresh_page=True)
        self.assertEqual(self.workflow.output.read_bytes(), b"external")
        self.workflow.output.write_bytes(original)
        with patch("ai_signal.issue_deletion.remove_unpublished_issue", side_effect=sqlite3.OperationalError):
            with self.assertRaises(ActionConflict):
                self.workflow.process_next()
        self.assertFalse(self.workflow.output.exists())
        staged, = self.workflow.staging.glob("deletion-*")
        self.assertEqual((staged / "removed.html").read_bytes(), original)
        self.assertTrue(self.workflow.process_next())
        self.assertTrue(self.workflow.process_next())
        self.assertFalse(staged.exists())
        self.assertEqual(self.client.get(self.detail).status_code, 404)

    def test_template_error_in_public_deletion_is_controlled_and_confirmation_can_be_retried(self):
        for day in (EARLIER, LATEST):
            publish(day, self.workflow.db_path, self.workflow.output)
        url, token, _ = self.confirmation_for(EARLIER)
        original_home = hashlib.sha256(self.workflow.output.read_bytes()).hexdigest()
        original_db = hashlib.sha256(self.workflow.db_path.read_bytes()).hexdigest()
        with patch("ai_signal.issue_deletion.render_page", side_effect=TemplateError("private fixture diagnostic")):
            response = self.post(url, confirmation=token)
        self.assertEqual(response.status_code, 409)
        self.assertIn("无法渲染公开首页", response.get_data(as_text=True))
        self.assertNotIn("private fixture diagnostic", response.get_data(as_text=True))
        self.assertEqual(hashlib.sha256(self.workflow.output.read_bytes()).hexdigest(), original_home)
        self.assertEqual(hashlib.sha256(self.workflow.db_path.read_bytes()).hexdigest(), original_db)
        self.assertEqual(list(self.workflow.staging.glob("deletion-*")), [])
        with self.workflow.read_database() as db:
            for table in ("issue_deletions", "published_issue_deletions"):
                self.assertEqual(db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0], 0)
        self.assertEqual(self.post(url, confirmation=token).status_code, 303)
        self.assertEqual(self.client.get(f"/issues/{EARLIER}").status_code, 404)
        self.assertEqual(list(self.workflow.staging.glob("deletion-*")), [])
        print(f"template failure: HTTP 409, homepage={original_home}, database={original_db}, no staging/journal; retry HTTP 303",
              flush=True)

    def test_committed_stage_cleanup_failure_resumes_without_replacing_public_homepage(self):
        for day in (EARLIER, LATEST):
            publish(day, self.workflow.db_path, self.workflow.output)
        original = self.workflow.output.read_bytes()
        backups = self.workflow.db_path.parent / "backups"
        snapshots = {path: path.read_bytes() for path in backups.glob("*/*")}
        unrelated = self.workflow.staging / ("deletion-" + "a" * 32)
        unrelated.mkdir()
        (unrelated / "old.html").write_bytes(b"another operation")
        url, token, _ = self.confirmation_for(EARLIER)
        unlink = Path.unlink

        def denied(path, *args, **kwargs):
            if path.name == "old.html" and path.parent != unrelated:
                raise PermissionError
            return unlink(path, *args, **kwargs)

        with patch.object(Path, "unlink", denied):
            response = self.post(url, confirmation=token)
        self.assertEqual(response.status_code, 303)
        self.assertIn("私有产物清理待完成", self.client.get(response.location).get_data(as_text=True))
        with self.workflow.read_database() as db:
            deletion = latest_issue_deletion(db, str(EARLIER))
            swap = dict(db.execute("SELECT * FROM published_issue_deletions WHERE id = ?", (deletion["id"],)).fetchone())
        self.assertEqual((swap["committed"], swap["staging_cleaned"], deletion["status"], deletion["error"]),
                         (1, 0, "pending", "permission"))
        self.assertEqual(self.client.get(f"/issues/{EARLIER}").status_code, 404)
        updated = self.workflow.output.read_bytes()
        self.assertEqual(hashlib.sha256(updated).hexdigest(), swap["new_sha256"])
        self.assertNotEqual(updated, original)
        staged = self.workflow.staging / f"deletion-{deletion['id']}"
        self.assertEqual((staged / "old.html").read_bytes(), original)
        code = """
import sys
from pathlib import Path
from unittest.mock import patch
from ai_signal.draft_workflow import DraftWorkflow
flow = DraftWorkflow(Path(sys.argv[1]), Path(sys.argv[2]))
with (patch('ai_signal.draft_workflow.time', return_value=int(sys.argv[3])),
      patch('ai_signal.issue_deletion.os.replace', side_effect=AssertionError('must only clean'))):
    assert flow.process_next()
    assert not flow.process_next()
"""
        worker = subprocess.run([sys.executable, "-c", code, str(self.workflow.db_path), str(self.workflow.output),
                                 str(deletion["retry_at"])], capture_output=True, text=True, timeout=25)
        self.assertEqual(worker.returncode, 0, worker.stderr)
        self.assertFalse(staged.exists())
        self.assertEqual((unrelated / "old.html").read_bytes(), b"another operation")
        self.assertEqual(self.workflow.output.read_bytes(), updated)
        for path, content in snapshots.items():
            self.assertEqual(path.read_bytes(), content)
        with self.workflow.read_database() as db:
            self.assertEqual(tuple(db.execute("SELECT committed, staging_cleaned, new_sha256 FROM published_issue_deletions").fetchone()),
                             (1, 1, swap["new_sha256"]))
            self.assertEqual(latest_issue_deletion(db, str(EARLIER))["status"], "complete")
        print(f"committed cleanup restart: operation={deletion['id']}, current={swap['new_sha256']}, snapshots unchanged",
              flush=True)

    def test_completed_legacy_swap_is_cleaned_after_migration_without_touching_new_generation(self):
        publish(LATEST, self.workflow.db_path, self.workflow.output)
        with patch("ai_signal.issue_deletion._remove_homepage_stage"):
            self.assertEqual(self.post(self.url, confirmation=self.token()).status_code, 303)
        stage, = self.workflow.staging.glob("deletion-*")
        self.assertTrue((stage / "removed.html").is_file())
        self.workflow.run_task(LATEST)
        task = self.workflow.get_task(LATEST)
        with self.workflow._write_database() as db, db:
            db.execute("ALTER TABLE published_issue_deletions DROP COLUMN staging_cleaned")
        restarted = DraftWorkflow(self.workflow.db_path, self.workflow.output)
        restarted.initialize_storage()
        extra = stage / "untouched.txt"
        extra.write_bytes(b"unregistered file")
        self.assertFalse(restarted.process_next())
        self.assertEqual(extra.read_bytes(), b"unregistered file")
        self.assertTrue((stage / "removed.html").is_file())
        extra.unlink()
        self.assertTrue(restarted.retry_deletion_cleanup(LATEST, stage.name.removeprefix("deletion-")).complete)
        self.assertFalse(stage.exists())
        self.assertEqual(restarted.get_task(LATEST), task)

    def test_rollback_preserves_scheduled_identity_and_old_trigger_stays_read_only(self):
        now = datetime(2026, 11, 19, 0, 10, tzinfo=UTC)
        schedule = ScheduledExecution(self.workflow.db_path, self.workflow.output, clock=lambda: now)
        schedule.save_schedule(True, "08:15")
        now += timedelta(minutes=8)
        trigger = schedule.poll()
        self.assertTrue(schedule.process_next())
        first = read_marker(self.workflow.output)
        self.assertIsNotNone(first.scheduled_token)
        original_run = schedule.get_run(trigger.scheduled_at_utc)
        publish(LATEST, self.workflow.db_path, self.workflow.output)
        url, token, _ = self.confirmation_for(LATEST)
        self.assertEqual(self.post(url, confirmation=token).status_code, 303)
        self.assertTrue(first.matches_artifact(read_marker(self.workflow.output)))
        url, token, _ = self.confirmation_for(EARLIER)
        self.assertEqual(self.post(url, confirmation=token).status_code, 303)
        publish(EARLIER, self.workflow.db_path, self.workflow.output)
        retired = schedule.get_run(trigger.scheduled_at_utc)
        self.assertEqual(retired.attempts, original_run.attempts)
        self.assertTrue(retired.edition_deleted)
        self.assertIsNone(retired.retry_kind)
        self.assertIsNone(read_marker(self.workflow.output).scheduled_token)
        with self.assertRaisesRegex(ActionConflict, "已删除"):
            schedule.submit_retry(trigger.scheduled_at_utc, original_run.version, action="retry")

    def test_prepared_release_is_deleted_without_touching_current_homepage(self):
        publish(EARLIER, self.workflow.db_path, self.workflow.output)
        self.workflow.run_task(LATEST)
        self.workflow.run_task(LATEST + timedelta(days=1))
        marker = read_marker(self.workflow.output)
        before = hashlib.sha256(self.workflow.output.read_bytes()).hexdigest()
        self.workflow.submit_publication(LATEST, 1)
        with patch("ai_signal.publish.write_text_atomically", side_effect=PermissionError):
            self.assertTrue(self.workflow.process_next())
        with self.workflow._write_database() as db, db:
            db.execute("""INSERT INTO deepseek_requests
                (id, edition_date, initiated_by, attempt_id, started_at_utc, status)
                SELECT 'isolated-request', edition_date, 'manual', analyze_attempt_id, created_at_utc, 'response'
                FROM production_tasks WHERE edition_date = ?""", (self.day,))
        token = self.token()
        cleared = ("items", "section_status", "editions", "runs", "production_tasks", "production_attempts",
                   "verified_drafts", "publication_approvals", "deepseek_requests")
        with self.workflow.read_database() as db:
            counts = {table: db.execute(f"SELECT COUNT(*) FROM {table} WHERE edition_date = ?",
                                        (self.day,)).fetchone()[0] for table in cleared}
        self.assertIn("v1", self.client.get(self.detail + "/preview?version=1").get_data(as_text=True))
        accepted = self.post(self.url + "?status=failed&q=2026", confirmation=token)
        self.assertEqual((accepted.status_code, accepted.location), (303, "/issues?status=failed&q=2026"))
        self.assertEqual(self.post(self.url, confirmation=token).status_code, 303)
        self.assertEqual(self.deletion()["status"], "complete")
        self.assertFalse((self.workflow.artifact_root / self.day).exists())
        for suffix in ("", "/status", "/published", "/preview?version=1", "/delete"):
            self.assertEqual(self.client.get(self.detail + suffix).status_code, 404)
        with self.workflow.read_database() as db:
            for table in cleared:
                self.assertIsNone(db.execute(f"SELECT 1 FROM {table} WHERE edition_date = ?", (self.day,)).fetchone(), table)
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])
        self.assertIsNotNone(self.workflow.get_task(LATEST + timedelta(days=1)))
        after = hashlib.sha256(self.workflow.output.read_bytes()).hexdigest()
        self.assertEqual(after, before)
        self.assertEqual(read_marker(self.workflow.output), marker)
        print(f"phase-1 evidence: homepage before={before} after={after} published_at={marker.published_at}; "
              f"rows before={counts}, after=0 for each table", flush=True)
        generation = self.deletion()["id"]
        self.assertEqual(self.post("/issues", date=self.day).status_code, 409)
        self.assertEqual(self.post("/issues", date=self.day, generation=generation).status_code, 303)
        self.assertTrue(self.workflow.process_next())
        self.assertEqual(self.client.get(self.detail + "/preview?version=1").status_code, 409)
        self.assertEqual(self.client.get(self.detail + f"/preview?version=1&generation={generation}").status_code, 200)
        self.assertEqual(self.post(self.detail + "/publish", version=1).status_code, 409)
        self.assertEqual(self.post(self.detail + "/regenerate", version=1).status_code, 409)
        self.assertEqual(self.post(self.detail + "/retry").status_code, 409)
        self.assertEqual(self.post(self.url, confirmation=token).status_code, 409)

    def test_permissions_restart_and_scheduled_history(self):
        self.workflow.run_task(LATEST)
        due = datetime(2026, 11, 20, 0, 10, tzinfo=UTC)
        schedule = ScheduledExecution(self.workflow.db_path, self.workflow.output, clock=lambda: due)
        schedule.save_schedule(True, "08:15")
        due += timedelta(minutes=7)
        waiting = schedule.poll()
        proof = self.proof()
        original = Path.unlink

        def permission(path, *args, **kwargs):
            if self.workflow.artifact_root in path.parents and path.parent.name == "collect":
                raise PermissionError
            return original(path, *args, **kwargs)

        with patch.object(Path, "unlink", permission):
            self.assertFalse(self.workflow.delete_issue(LATEST, "", proof).complete)
        pending = self.deletion()
        self.assertEqual((pending["status"], pending["error"]), ("pending", "permission"))
        with self.assertRaises(ActionConflict):
            self.workflow.submit_action(LATEST, "start", generation=pending["id"])
        with self.assertRaisesRegex(ValueError, "清理私有产物"):
            publish(LATEST, self.workflow.db_path, self.workflow.output)
        with schedule.claim(waiting.scheduled_at_utc) as result:
            self.assertEqual((result.trigger.status, result.trigger.reason), ("skipped", "edition_deleted"))
        schedule.save_schedule(False, "08:15")
        code = """
import sys
from datetime import UTC, datetime
from pathlib import Path
from time import monotonic, sleep
from unittest.mock import patch
from ai_signal.draft_workflow import DraftWorkflow
from ai_signal.workbench import create_app
flow = DraftWorkflow(Path(sys.argv[1]), Path(sys.argv[2]))
app = create_app(flow, schedule_clock=lambda: datetime(2026, 11, 20, 0, 18, tzinfo=UTC))
with patch('ai_signal.draft_workflow.time', return_value=int(sys.argv[3])), app.extensions['workbench_worker']:
    deadline = monotonic() + 5
    while monotonic() < deadline:
        with flow.read_database() as db:
            if db.execute("SELECT status FROM issue_deletions").fetchone()[0] == 'complete':
                break
        sleep(.05)
    else:
        raise RuntimeError('cleanup did not resume in the restarted worker')
"""
        worker = subprocess.run([sys.executable, "-c", code, str(self.workflow.db_path), str(self.workflow.output),
                                 str(pending["retry_at"])], capture_output=True, text=True, timeout=20)
        self.assertEqual(worker.returncode, 0, worker.stderr)
        self.assertEqual(self.deletion()["status"], "complete")
        self.workflow.run_task(LATEST)
        run = schedule.get_run(waiting.scheduled_at_utc)
        self.assertTrue(run.edition_deleted)
        self.assertFalse(run.has_issue)
        with self.assertRaisesRegex(ActionConflict, "期次已删除"):
            schedule.submit_retry(waiting.scheduled_at_utc, 1, action="retry")

    def test_rollback_and_stale_confirmation_after_approval(self):
        self.workflow.run_task(LATEST)
        proof = self.proof()

        def fail(db, day):
            remove_unpublished_issue(db, day)
            raise sqlite3.IntegrityError("isolated rollback")

        with patch("ai_signal.issue_deletion.remove_unpublished_issue", side_effect=fail):
            with self.assertRaises(sqlite3.IntegrityError):
                self.workflow.delete_issue(LATEST, "", proof)
        self.assertTrue((self.workflow.artifact_root / self.day).is_dir())
        self.assertEqual(self.proof(), proof)
        with self.workflow.read_database() as db:
            self.assertIsNone(latest_issue_deletion(db, self.day))
        with ThreadPoolExecutor() as pool:
            pool.submit(self.workflow.submit_publication, LATEST, 1).result()
            with self.assertRaises(DeletionConflict):
                pool.submit(self.workflow.delete_issue, LATEST, "", proof).result()

    def test_scheduled_claim_lock_and_historical_attempt_survive_deletion(self):
        now = datetime(2026, 11, 20, 0, 10, tzinfo=UTC)
        schedule = ScheduledExecution(self.workflow.db_path, self.workflow.output, clock=lambda: now)
        schedule.save_schedule(True, "08:15")
        now += timedelta(minutes=8)
        trigger = schedule.poll()
        with schedule.claim(trigger.scheduled_at_utc) as claimed:
            self.assertTrue(claimed.newly_claimed)
            with self.assertRaises(PublicationBusy):
                self.workflow.delete_issue(LATEST, "", "")
        self.assertIsNone(self.proof())
        self.assertTrue(schedule.process_next())
        interrupted = schedule.get_run(trigger.scheduled_at_utc)
        self.assertEqual(interrupted.status, "interrupted")
        schedule.submit_retry(trigger.scheduled_at_utc, interrupted.version, action="retry")
        with patch("ai_signal.publish.write_text_atomically", side_effect=PermissionError):
            self.assertTrue(schedule.process_next())
        before = schedule.get_run(trigger.scheduled_at_utc)
        self.assertEqual(before.status, "failed")
        with self.workflow.read_database() as db:
            automatic = self.workflow.db_path.parent / owned_automatic_directory(db, self.workflow.db_path.name, self.day)
        self.assertTrue((automatic / "candidates.json").is_file())
        self.assertEqual(self.workflow.delete_issue(LATEST, "", self.proof()), CleanupResult(True, False))
        after = schedule.get_run(trigger.scheduled_at_utc)
        self.assertEqual(after.attempts, before.attempts)
        self.assertTrue(after.edition_deleted)
        self.assertIsNone(after.retry_kind)
        self.assertFalse(automatic.exists())

    def test_active_cli_holds_shared_lock_and_published_marker_is_proof(self):
        entered, unblock = Event(), Event()
        def collect(day, path, *, settings):
            entered.set()
            if not unblock.wait(5):
                raise TimeoutError
            make_candidates(day, path, settings=settings)

        with patch("ai_signal.production.collect", side_effect=collect), ThreadPoolExecutor() as pool:
            task = pool.submit(publish, LATEST, self.workflow.db_path, self.workflow.output)
            try:
                self.assertTrue(entered.wait(4))
                with self.assertRaises(PublicationBusy):
                    self.workflow.delete_issue(LATEST, "", "stale")
            finally:
                unblock.set()
            task.result(5)
        with self.workflow._write_database() as db, db:
            db.execute("UPDATE editions SET published_at_utc = NULL WHERE edition_date = ?", (self.day,))
        self.assertEqual(self.client.get(self.url).status_code, 409)
        with self.assertRaises(DeletionConflict):
            self.workflow.delete_issue(LATEST, "", "stale")

    def test_unknown_file_and_missing_file(self):
        self.workflow.run_task(LATEST)
        directory = self.workflow.artifact_root / self.day
        unknown = directory / "untouched.txt"
        unknown.write_text("unowned")
        with self.assertRaises(DeletionConflict):
            self.workflow.delete_issue(LATEST, "", self.proof())
        self.assertEqual(unknown.read_text(), "unowned")
        unknown.unlink()
        file = next((directory / "collect").iterdir())
        file.unlink()
        self.assertTrue(self.workflow.delete_issue(LATEST, "", self.proof()).complete)

    def test_shared_legacy_artifacts_survive_deletion_and_same_day_cli_rebuild(self):
        other = DraftWorkflow(self.workflow.db_path.with_name("other.sqlite3"),
                              self.root / "other-public" / "index.html")
        legacy = self.workflow.db_path.parent / "editions" / self.day
        with (patch("ai_signal.publish.automatic_directory", return_value=legacy),
              patch("ai_signal.production.analyze", side_effect=OSError("offline model failure"))):
            for flow in (self.workflow, other):
                with self.assertRaises(PublicationFailure):
                    publish(LATEST, flow.db_path, flow.output)
        candidate = legacy / "candidates.json"
        content = candidate.read_bytes()
        modification = candidate.stat().st_mtime_ns
        other_task = other.get_task(LATEST)
        for flow in (self.workflow, other):
            attempt = flow.get_task(LATEST)["active_artifacts"]["collect"]
            self.assertEqual(attempt["artifact_path"], candidate.name)
            self.assertEqual(attempt["sha256"], hashlib.sha256(content).hexdigest())
        response = self.post(self.url, confirmation=self.token())
        self.assertEqual(response.status_code, 303)
        result = self.client.get(response.location).get_data(as_text=True)
        self.assertIn("旧版自动制作文件无法确认由本库独占，已保留", result)
        self.assertEqual((self.deletion()["status"], self.deletion()["retained_legacy"]), ("complete", 1))
        self.assertIsNone(self.workflow.get_task(LATEST))
        self.assertEqual(other.get_task(LATEST), other_task)
        with other.read_database() as db:
            self.assertEqual(automatic_directory(db, other.db_path, self.day), legacy)
        self.assertEqual(verified_automatic_artifacts(LATEST, legacy), {"collect"})
        with patch("ai_signal.production.collect", side_effect=make_candidates) as collect:
            publish(LATEST, self.workflow.db_path, self.workflow.output)
        collect.assert_called_once()
        new_file = collect.call_args.args[1]
        self.assertNotEqual(new_file, candidate)
        self.assertEqual(new_file.read_bytes(), content)
        self.assertEqual((candidate.read_bytes(), candidate.stat().st_mtime_ns), (content, modification))
        self.assertEqual(other.get_task(LATEST), other_task)
        self.assertEqual(verified_automatic_artifacts(LATEST, legacy), {"collect"})

    def test_worker_sanitizes_already_pending_legacy_manifest(self):
        self.workflow.run_task(LATEST)
        legacy = self.workflow.db_path.parent / "editions" / self.day
        legacy.mkdir(parents=True)
        candidate = legacy / "candidates.json"
        candidate.write_bytes(b"legacy")
        with patch("ai_signal.draft_workflow.cleanup_locked", return_value=CleanupResult(False, False)):
            self.workflow.delete_issue(LATEST, "", self.proof())
        deletion = self.deletion()
        manifest = json.loads(deletion["artifacts_json"])
        info = candidate.stat()
        manifest[candidate.relative_to(self.workflow.db_path.parent).as_posix()] = [info.st_dev, info.st_ino, False]
        with self.workflow._write_database() as db, db:
            db.execute("UPDATE issue_deletions SET artifacts_json = ?, retained_legacy = 0 WHERE id = ?",
                       (json.dumps(manifest), deletion["id"]))
        restarted = DraftWorkflow(self.workflow.db_path, self.workflow.output)
        self.assertTrue(restarted.process_next())
        self.assertEqual(candidate.read_bytes(), b"legacy")
        self.assertEqual((self.deletion()["status"], self.deletion()["retained_legacy"]), ("complete", 1))
        self.assertFalse((self.workflow.artifact_root / self.day).exists())

    def test_invalid_written_candidates_can_be_deleted_and_remade_in_workbench(self):
        other = DraftWorkflow(self.workflow.db_path.with_name("other.sqlite3"),
                              self.root / "other-public" / "index.html")
        with patch("ai_signal.production.analyze", side_effect=OSError("offline model failure")):
            with self.assertRaises(PublicationFailure):
                publish(LATEST, other.db_path, other.output)
        other_task = other.get_task(LATEST)
        other_file = other.db_path.parent / other_task["active_artifacts"]["collect"]["artifact_path"]
        legacy_file = other.db_path.parent / "editions" / self.day / "candidates.json"
        make_candidates(LATEST, legacy_file)
        untouched = {path: (path.read_bytes(), path.stat().st_mtime_ns) for path in (other_file, legacy_file)}

        def write_invalid(day, path, *, settings):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("{}", encoding="utf-8")

        with patch("ai_signal.production.collect", side_effect=write_invalid):
            with self.assertRaises(PublicationFailure) as failure:
                publish(LATEST, self.workflow.db_path, self.workflow.output)
        self.assertEqual(failure.exception.stage, "collect")
        attempt, = self.workflow.get_task(LATEST)["attempts"]
        self.assertEqual((attempt["stage"], attempt["status"], attempt["sha256"]), ("collect", "failed", None))
        candidate = self.workflow.db_path.parent / attempt["artifact_path"]
        self.assertEqual(candidate.read_bytes(), b"{}")
        detail = self.client.get(self.detail).get_data(as_text=True)
        self.assertIn('id="delete-issue"', detail)
        result = self.post(self.url, confirmation=self.token())
        self.assertEqual(result.status_code, 303)
        self.assertIn("旧版自动制作文件无法确认由本库独占，已保留",
                      self.client.get(result.location).get_data(as_text=True))
        self.assertEqual(self.deletion()["status"], "complete")
        self.assertFalse(candidate.parent.exists())
        self.assertEqual(self.client.get(self.detail).status_code, 404)
        with patch("ai_signal.production.collect", side_effect=make_candidates) as collect:
            self.assertEqual(self.post("/issues", date=self.day, generation=self.deletion()["id"]).status_code, 303)
            self.assertTrue(self.workflow.process_next())
        collect.assert_called_once()
        self.assertEqual(self.workflow.get_task(LATEST)["status"], "ready_for_review")
        self.assertEqual(other.get_task(LATEST), other_task)
        for path, evidence in untouched.items():
            self.assertEqual((path.read_bytes(), path.stat().st_mtime_ns), evidence)

    def test_automatic_cleanup_keeps_digest_and_identity_checks(self):
        with patch("ai_signal.production.analyze", side_effect=OSError("offline model failure")):
            with self.assertRaises(PublicationFailure):
                publish(LATEST, self.workflow.db_path, self.workflow.output)
        attempt = self.workflow.get_task(LATEST)["active_artifacts"]["collect"]
        candidate = self.workflow.db_path.parent / attempt["artifact_path"]
        original = candidate.read_bytes()
        candidate.write_bytes(b"modified before acceptance")
        self.assertEqual(self.post(self.url, confirmation=self.token()).status_code, 409)
        self.assertIsNotNone(self.workflow.get_task(LATEST))
        candidate.write_bytes(original)

        with patch("ai_signal.draft_workflow.cleanup_locked", return_value=CleanupResult(False, False)):
            self.assertEqual(self.post(self.url, confirmation=self.token()).status_code, 303)
        operation = self.deletion()["id"]
        replaced = candidate.with_name("replacement")
        replaced.write_bytes(original)
        replaced.replace(candidate)
        self.assertFalse(self.workflow.retry_deletion_cleanup(LATEST, operation).complete)
        self.assertEqual(self.deletion()["error"], "artifact_changed")
        self.assertEqual(candidate.read_bytes(), original)

    def test_overview_recovers_when_first_issue_is_deleted_between_reads(self):
        for has_remaining in (False, True):
            with self.subTest(has_remaining=has_remaining):
                if has_remaining:
                    self.workflow.run_task(EARLIER)
                self.workflow.run_task(LATEST)
                proof = self.proof()
                if has_remaining:
                    generation = self.deletion()["id"]
                else:
                    generation = ""
                original = self.workflow.read_database
                deleted = False

                @contextmanager
                def interleaved():
                    nonlocal deleted
                    with original() as db:
                        yield db
                    if not deleted:
                        deleted = True
                        self.assertTrue(self.workflow.delete_issue(LATEST, generation, proof).complete)

                with patch.object(self.workflow, "read_database", interleaved):
                    overview = self.client.get("/")
                self.assertTrue(deleted)
                self.assertEqual(overview.status_code, 200)
                text = overview.get_data(as_text=True)
                self.assertNotIn(self.detail, text)
                if has_remaining:
                    self.assertIn(f'id="focus-heading">{EARLIER} 期', text)
                    self.assertIn(f'/issues/{EARLIER}', text)
                else:
                    self.assertIn("暂无期次记录", text)
                self.assertEqual(self.client.get(self.detail).status_code, 404)
        generation = self.deletion()["id"]
        self.workflow.run_task(LATEST)
        self.assertIn(f"/preview?version=1&amp;generation={generation}",
                      self.client.get("/").get_data(as_text=True))

    def test_snapshot_archive_that_disagrees_with_its_database_blocks_deletion(self):
        publish(EARLIER, self.workflow.db_path, self.workflow.output)
        self.workflow.run_task(LATEST)
        snapshot = self.workflow.db_path.parent / "backups" / str(EARLIER) / "index.html"
        html = snapshot.read_text(encoding="utf-8")
        self.assertIn('"history": []', html)
        snapshot.write_text(html.replace('"history": []', f'"history": [{{"date": "{self.day}"}}]', 1),
                            encoding="utf-8")
        with self.assertRaisesRegex(DeletionConflict, "无法确认该期从未上线"):
            self.workflow.delete_issue(LATEST, "", self.proof())
        self.assertIsNotNone(self.workflow.get_task(LATEST))

    def test_symlink_in_artifact_path_never_reaches_outside_target(self):
        self.workflow.run_task(LATEST)
        directory = self.workflow.artifact_root / self.day
        outside = self.root / "outside"
        outside.mkdir()
        sentinel = outside / "sentinel"
        sentinel.write_text("preserve")
        link = directory / "foreign"
        try:
            link.symlink_to(outside, target_is_directory=True)
        except OSError:
            self.skipTest("该账户无法创建符号链接")
        with self.assertRaisesRegex(DeletionConflict, "路径包含链接"):
            self.workflow.delete_issue(LATEST, "", self.proof())
        self.assertEqual(sentinel.read_text(), "preserve")
        self.assertTrue(link.is_symlink())
        self.assertIsNotNone(self.workflow.get_task(LATEST))

    def test_csrf_origin_invalid_dates_and_get(self):
        self.workflow.run_task(LATEST)
        token = self.token()
        with self.client.session_transaction() as cookie:
            csrf = cookie["csrf"]
        self.assertEqual(self.client.post(self.url, data={"confirmation": token}).status_code, 403)
        self.assertEqual(self.client.post(self.url, headers={"Origin": "https://unrelated.test"},
                                          data={"csrf": csrf, "confirmation": token}).status_code, 403)
        self.assertEqual(self.post("/issues/not-a-date/delete", confirmation=token).status_code, 400)
        self.assertEqual(self.post(self.url, confirmation="unsigned").status_code, 400)
        self.assertIsNotNone(self.workflow.get_task(LATEST))
