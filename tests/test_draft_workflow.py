import io
import json
import os
import sqlite3
import subprocess
import sys
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from unittest.mock import patch

import httpx

from ai_signal.analysis import analyze
from ai_signal.collection_http import Budget
from ai_signal.deepseek import MAX_ATTEMPTS
from ai_signal.draft_workflow import DraftWorkflow
from ai_signal.file_output import write_text_atomically
from ai_signal.publication_files import PublicationBusy, publication_lock, read_marker
from ai_signal.publish import publish
from ai_signal.storage import initialize
from test_analysis import KEY, completion, fixture, fixture_settings
from test_publish import EARLIER, LATEST, make_candidates, make_draft


OFFICIAL_TABLES = ("editions", "items", "item_sources", "section_status", "runs")


def make_draft_with_usage(candidates, output, *, model=None, settings=None):
    make_draft(candidates, output)
    data = json.loads(output.read_bytes())
    data.update(model=model or "deepseek-flash", usage={"total_tokens": 35}, attempts=1, elapsed_seconds=0.5)
    write_text_atomically(output, json.dumps(data, ensure_ascii=False))


class DraftWorkflowTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.db = self.root / "private" / "brief.sqlite3"
        self.output = self.root / "public" / "index.html"
        self.workflow = DraftWorkflow(self.db, self.output)
        self.collect = self.start_patch("ai_signal.production.collect", side_effect=make_candidates)
        self.analyze = self.start_patch("ai_signal.production.analyze", side_effect=make_draft_with_usage)

    def start_patch(self, target, **options):
        replacement = patch(target, **options)
        self.addCleanup(replacement.stop)
        return replacement.start()

    def query(self, sql, parameters=()):
        with closing(sqlite3.connect(self.db)) as db:
            return db.execute(sql, parameters).fetchall()

    def published_data(self):
        return {table: self.query(f"SELECT * FROM {table} ORDER BY rowid") for table in OFFICIAL_TABLES}

    def artifact(self, task, stage):
        return Path(task["artifact_root"]) / task["active_artifacts"][stage]["artifact_path"]

    def test_ready_draft_is_private_and_idempotent(self):
        with redirect_stdout(io.StringIO()):
            publish(EARLIER, self.db, self.output)
        previous = self.published_data()
        original = self.output.read_bytes(), read_marker(self.output)
        backups_root = self.db.parent / "backups"
        backups = {file: file.read_bytes() for file in backups_root.rglob("*") if file.is_file()}
        self.collect.reset_mock()
        self.analyze.reset_mock()

        self.assertIsNone(self.workflow.get_task(LATEST))
        task = self.workflow.create_task(LATEST)
        self.assertEqual((task["status"], task["initiated_by"]), ("queued", "manual"))
        self.assertEqual(self.workflow.create_task(LATEST, initiated_by="automatic"), task)
        ready = self.workflow.run_task(LATEST)
        self.assertEqual((ready["status"], ready["draft_version"]), ("ready_for_review", 1))
        self.assertEqual(ready, self.workflow.run_task(LATEST))
        self.assertEqual(ready, self.workflow.retry_task(LATEST))
        self.collect.assert_called_once()
        self.analyze.assert_called_once()
        self.assertEqual([row["stage"] for row in ready["attempts"]], ["collect", "analyze", "validate"])
        for row in ready["attempts"]:
            self.assertEqual(row["status"], "success")
            self.assertTrue(row["started_at_utc"] <= row["finished_at_utc"])
        verified = json.loads(self.artifact(ready, "validate").read_bytes())
        self.assertEqual(verified["edition_date"], str(LATEST))
        self.assertEqual(verified["window_start_utc"], "2026-11-19T00:00:00Z")
        self.assertEqual(verified["window_end_utc"], "2026-11-20T00:00:00Z")
        collect, analyze, validate = ready["attempts"]
        self.assertEqual(verified["candidates_sha256"], collect["sha256"])
        self.assertEqual(verified["analysis_sha256"], analyze["sha256"])
        self.assertEqual(analyze["input_sha256"], collect["sha256"])
        self.assertEqual(validate["input_sha256"], analyze["sha256"])
        self.assertEqual(collect["summary"]["sections"]["github"]["archive"]["validated_hours"], 24)
        self.assertGreater(collect["summary"]["sections"]["politics"]["healthy_sources"], 0)
        self.assertEqual(analyze["summary"]["usage"], {"total_tokens": 35})
        self.assertEqual(analyze["summary"]["model"], "deepseek-flash")
        draft = json.loads(self.artifact(ready, "analyze").read_bytes())
        self.assertEqual({item["section"] for item in draft["items"]}, {"github", "politics", "technology"})
        self.assertTrue(all(item["sources"] for item in draft["items"]))
        self.assertEqual(self.published_data(), previous)
        self.assertEqual((self.output.read_bytes(), read_marker(self.output)), original)
        self.assertEqual({file: file.read_bytes() for file in backups_root.rglob("*") if file.is_file()}, backups)
        self.assertFalse((self.db.parent / "editions" / str(LATEST)).exists())

    def test_concurrent_calls_and_legacy_locks_allow_only_one_worker(self):
        entered, release = Event(), Event()

        def hold_collection(day, target, *, settings=None):
            entered.set()
            if not release.wait(10):
                raise TimeoutError("未释放测试采集")
            make_candidates(day, target)

        self.collect.side_effect = hold_collection
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(self.workflow.run_task, LATEST)
            try:
                self.assertTrue(entered.wait(10))
                duplicate = DraftWorkflow(self.db, self.output)
                task = duplicate.get_task(LATEST)
                self.assertEqual((task["status"], task["current_stage"]), ("running", "collect"))
                with self.assertRaises(PublicationBusy):
                    duplicate.run_task(LATEST)
                with self.assertRaises(PublicationBusy):
                    publish(LATEST, self.db, self.output)
                self.analyze.assert_not_called()
            finally:
                release.set()
            self.assertEqual(future.result(timeout=10)["status"], "ready_for_review")

        self.assertEqual(self.query("SELECT COUNT(*) FROM production_tasks"), [(1,)])
        self.collect.assert_called_once()
        self.analyze.assert_called_once()
        lock_paths = (
            self.root / ".public-staging" / ".index.html.publish.lock",
            self.db.with_name(f".{self.db.name}.publish.lock"),
        )
        for lock in lock_paths:
            with self.subTest(lock=lock), publication_lock(lock), self.assertRaises(PublicationBusy):
                self.workflow.run_task(EARLIER)
        self.assertIsNone(self.workflow.get_task(EARLIER))

    def test_failed_ai_retry_reuses_candidates_across_connections(self):
        self.analyze.side_effect = ValueError("敏感的替身错误")
        failed = self.workflow.run_task(LATEST)
        self.assertEqual((failed["status"], failed["current_stage"]), ("failed", "analyze"))
        self.assertEqual(failed["error"], "stage_failed")
        self.assertEqual(failed["attempts"][-1]["error"], "stage_failed")
        self.assertNotIn("敏感的替身错误", str(failed))
        candidate = self.artifact(failed, "collect")
        original = candidate.read_bytes()
        new_workflow = DraftWorkflow(self.db, self.output)
        self.assertEqual(failed, new_workflow.get_task(LATEST))
        self.assertEqual(failed, new_workflow.run_task(LATEST))
        self.analyze.assert_called_once()
        self.analyze.side_effect = make_draft_with_usage
        ready = new_workflow.retry_task(LATEST)
        self.assertEqual(ready["status"], "ready_for_review")
        self.assertEqual(self.artifact(ready, "collect"), candidate)
        self.assertEqual(candidate.read_bytes(), original)
        self.assertEqual([(a["stage"], a["status"]) for a in ready["attempts"]], [
            ("collect", "success"), ("analyze", "failed"), ("collect", "reused"),
            ("analyze", "success"), ("validate", "success"),
        ])
        self.collect.assert_called_once()
        self.assertEqual(self.analyze.call_count, 2)

    def test_deepseek_failure_codes_survive_reopening_and_retry(self):
        self.analyze.side_effect = analyze
        raw_response = "untrusted-response-marker"
        client_class = httpx.Client
        requests = []

        def respond(request):
            requests.append(request)
            if status == "timeout":
                raise httpx.ReadTimeout(f"{KEY} {raw_response}", request=request)
            if status == 200:
                return completion(fixture("reply.json"))
            return httpx.Response(status, json={"error": {"message": f"{KEY} {raw_response}"}})

        def client_factory(**options):
            return client_class(transport=httpx.MockTransport(respond), **options)

        failures = (
            (None, "deepseek_missing_key", 0),
            (401, "deepseek_auth_failed", 1),
            (402, "deepseek_insufficient_balance", 1),
            ("timeout", "deepseek_temporary_failure", MAX_ATTEMPTS),
            (429, "deepseek_temporary_failure", MAX_ATTEMPTS),
            (503, "deepseek_temporary_failure", MAX_ATTEMPTS),
        )
        with (patch("ai_signal.analysis.httpx.Client", side_effect=client_factory),
              patch.object(Budget, "wait", return_value=True), redirect_stdout(io.StringIO())):
            for index, (status, code, attempts) in enumerate(failures):
                with self.subTest(status=status):
                    requests.clear()
                    workflow = DraftWorkflow(self.db, self.output)
                    start = workflow.retry_task if index else workflow.run_task
                    fixture_settings(self.db, KEY if status is not None else "")
                    with patch.dict(os.environ, {"DEEPSEEK_MODEL": ""}):
                        failed = start(LATEST)
                        self.assertEqual(len(requests), attempts)
                        reopened = DraftWorkflow(self.db, self.output)
                        self.assertEqual(reopened.get_task(LATEST), failed)
                        self.assertEqual(reopened.run_task(LATEST), failed)
                        self.assertEqual(len(requests), attempts)
                    self.assertEqual((failed["status"], failed["current_stage"], failed["error"]),
                                     ("failed", "analyze", code))
                    attempt = failed["attempts"][-1]
                    if index == 0:
                        candidate = self.artifact(failed, "collect")
                        original = candidate.read_bytes()
                    self.assertEqual((attempt["stage"], attempt["status"], attempt["error"]),
                                     ("analyze", "failed", code))
                    self.assertEqual(attempt["summary"]["model"], "deepseek-flash")
                    self.assertEqual(attempt["summary"]["attempts"], attempts)
                    self.assertIsNone(attempt["summary"]["usage"])
                    if attempts:
                        self.assertGreaterEqual(attempt["summary"]["elapsed_seconds"], 0)
                    self.assertEqual(self.artifact(failed, "collect"), candidate)
                    self.assertEqual(candidate.read_bytes(), original)

            status = 200
            with patch.dict(os.environ, {"DEEPSEEK_MODEL": ""}):
                ready = DraftWorkflow(self.db, self.output).retry_task(LATEST)

        self.assertEqual((ready["status"], ready["error"]), ("ready_for_review", None))
        self.assertEqual(self.artifact(ready, "collect"), candidate)
        self.assertEqual(candidate.read_bytes(), original)
        self.collect.assert_called_once()
        self.assertEqual(self.query("SELECT error FROM production_attempts WHERE status = 'failed' ORDER BY id"),
                         [(code,) for _, code, _ in failures])
        for secret in (KEY, raw_response):
            self.assertNotIn(secret, json.dumps(ready))
            self.assertNotIn(secret.encode(), self.db.read_bytes())

    def test_rejects_missing_candidate_changed_source_and_mismatched_association(self):
        first = self.workflow.run_task(LATEST)
        analyze_path = self.artifact(first, "analyze")
        draft = json.loads(analyze_path.read_bytes())
        draft["items"][0]["sources"][0]["url"] = "https://example.org/changed"
        analyze_path.write_text(json.dumps(draft, ensure_ascii=False), encoding="utf-8")
        invalid = self.workflow.run_task(LATEST)
        self.assertEqual((invalid["status"], invalid["current_stage"], invalid["error"]),
                         ("failed", "analyze", "analysis_artifact_invalid"))
        self.assertEqual(invalid["attempts"][-1]["summary"], {"verification_only": True})
        self.assertEqual(invalid["attempts"][1]["summary"]["usage"], {"total_tokens": 35})
        self.assertEqual(list(invalid["active_artifacts"]), ["collect"])
        second = self.workflow.retry_task(LATEST)
        self.assertEqual(second["draft_version"], 2)
        self.collect.assert_called_once()

        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("UPDATE production_attempts SET input_sha256 = 'mismatch' WHERE id = ?",
                       (second["active_artifacts"]["analyze"]["id"],))
        self.assertEqual(self.workflow.run_task(LATEST)["current_stage"], "analyze")
        self.artifact(second, "collect").unlink()
        invalid = self.workflow.run_task(LATEST)
        self.assertEqual(invalid["current_stage"], "collect")
        self.assertEqual(invalid["active_artifacts"], {})
        self.assertEqual(self.analyze.call_count, 2)
        third = self.workflow.retry_task(LATEST)
        self.assertEqual((third["status"], third["draft_version"]), ("ready_for_review", 3))
        self.assertEqual(self.collect.call_count, 2)
        self.assertEqual(self.analyze.call_count, 3)

    def test_invalid_new_window_and_source_never_reach_review(self):
        def wrong_window(day, path, *, settings=None):
            make_candidates(day, path)
            raw = json.loads(path.read_bytes())
            raw["window_end_utc"] = raw["window_start_utc"]
            path.write_text(json.dumps(raw), encoding="utf-8")

        self.collect.side_effect = wrong_window
        invalid = self.workflow.run_task(LATEST)
        self.assertEqual((invalid["status"], invalid["current_stage"]), ("failed", "collect"))
        self.analyze.assert_not_called()

        def wrong_source(candidates, path, *, model=None, settings=None):
            make_draft(candidates, path)
            draft = json.loads(path.read_bytes())
            draft["items"][0]["sources"][0]["url"] = "https://example.org/unverified"
            path.write_text(json.dumps(draft), encoding="utf-8")

        self.collect.side_effect = make_candidates
        self.analyze.side_effect = wrong_source
        invalid = self.workflow.retry_task(LATEST)
        self.assertEqual((invalid["status"], invalid["current_stage"]), ("failed", "analyze"))
        self.assertEqual(invalid["draft_version"], 0)
        self.assertEqual(list(invalid["active_artifacts"]), ["collect"])

    def test_validation_retry_reuses_both_inputs(self):
        with patch("ai_signal.draft_workflow.write_text_atomically", side_effect=OSError("校验证据写入失败")):
            failed = self.workflow.run_task(LATEST)
        self.assertEqual((failed["status"], failed["current_stage"]), ("failed", "validate"))
        self.assertEqual(list(failed["active_artifacts"]), ["collect", "analyze"])
        ready = self.workflow.retry_task(LATEST)
        self.assertEqual((ready["status"], ready["draft_version"]), ("ready_for_review", 1))
        self.assertEqual([a["status"] for a in ready["attempts"]][-3:], ["reused", "reused", "success"])
        self.collect.assert_called_once()
        self.analyze.assert_called_once()

    def test_restart_reconciles_actual_process_exit_before_and_after_model_output(self):
        script = """
import os
import sys
from datetime import date
from pathlib import Path
from unittest.mock import patch
sys.path.insert(0, str(Path.cwd() / "tests"))
from ai_signal.draft_workflow import DraftWorkflow
from test_publish import make_candidates, make_draft

def crash(candidates, output, *, model=None, settings=None):
    if sys.argv[4] == "saved":
        make_draft(candidates, output)
    os._exit(23)

with patch("ai_signal.production.collect", side_effect=make_candidates), patch(
    "ai_signal.production.analyze", side_effect=crash
):
    DraftWorkflow(Path(sys.argv[1]), Path(sys.argv[2])).run_task(date.fromisoformat(sys.argv[3]))
"""
        for day, mode in ((EARLIER, "saved"), (LATEST, "missing")):
            with self.subTest(mode=mode):
                exited = subprocess.run([sys.executable, "-c", script, str(self.db), str(self.output), str(day), mode],
                                        capture_output=True, text=True, timeout=20)
                self.assertEqual(exited.returncode, 23, exited.stderr)
                self.assertEqual(self.workflow.get_task(day)["status"], "running")
                resumed = self.workflow.run_task(day)
                self.assertEqual(resumed["status"], "ready_for_review" if mode == "saved" else "interrupted")
                self.assertEqual(resumed["attempts"][1]["status"], "success" if mode == "saved" else "interrupted")
                self.collect.assert_not_called()
                self.analyze.assert_not_called()
        self.assertEqual(self.workflow.run_task(LATEST)["status"], "interrupted")
        self.assertEqual(self.workflow.retry_task(LATEST)["status"], "ready_for_review")
        self.collect.assert_not_called()
        self.analyze.assert_called_once()

    def test_additive_migration_preserves_old_published_and_prepared_records(self):
        with redirect_stdout(io.StringIO()):
            publish(EARLIER, self.db, self.output)
        with redirect_stdout(io.StringIO()), patch(
            "ai_signal.publish.write_text_atomically", side_effect=OSError("旧版本换页中断"),
        ):
            with self.assertRaises(ValueError):
                publish(LATEST, self.db, self.output)
        self.assertEqual(self.query("SELECT published_at_utc FROM editions WHERE edition_date = ?", (str(LATEST),)),
                         [(None,)])
        # Take an isolated V1-shaped copy, containing the published edition and a prepared one.
        legacy_db = self.db.with_name("legacy.sqlite3")
        with closing(sqlite3.connect(self.db)) as source, closing(sqlite3.connect(legacy_db)) as target:
            source.backup(target)
            target.executescript("DROP TABLE publication_approvals; DROP TABLE production_attempts; "
                                 "DROP TABLE production_tasks; ALTER TABLE runs DROP COLUMN outcome;")
        self.db = legacy_db
        legacy = self.published_data()
        workflow = DraftWorkflow(legacy_db, self.output)
        self.assertIsNone(workflow.get_task(LATEST))
        self.assertEqual(self.query("SELECT name FROM sqlite_master WHERE name LIKE 'production_%'"), [])
        with closing(sqlite3.connect(legacy_db)) as db:
            initialize(db)
            initialize(db)
        migrated = self.published_data()
        self.assertTrue(all(row[-1] is None for row in migrated["runs"]))
        migrated["runs"] = [row[:-1] for row in migrated["runs"]]
        self.assertEqual(migrated, legacy)
        self.assertEqual(self.query("PRAGMA foreign_key_check"), [])

        self.collect.reset_mock()
        self.analyze.reset_mock()
        with redirect_stdout(io.StringIO()):
            publish(LATEST, legacy_db, self.output)
        self.assertEqual(read_marker(self.output).edition_date, str(LATEST))
        self.collect.assert_not_called()
        self.analyze.assert_not_called()
        automatic = workflow.get_task(LATEST)
        self.assertEqual((automatic["initiated_by"], automatic["automatic_status"]), ("automatic", "published"))
