import io
import json
import os
import sqlite3
import unittest
from contextlib import closing, redirect_stderr, redirect_stdout
from datetime import UTC, datetime, timedelta
from pathlib import Path
from shutil import copyfile
from tempfile import TemporaryDirectory
from unittest.mock import patch

import httpx

from ai_signal.deepseek_usage import RequestLedger, edition_usage, utc_stamp
from ai_signal.draft_workflow import DraftWorkflow
from ai_signal.publication_files import read_marker, verify_snapshot
from ai_signal.publish import publish
from ai_signal.storage import initialize
from ai_signal.task_records import TaskRecords
from test_analysis import KEY, completion, fixture, fixture_settings
from test_draft_workflow import make_draft_with_usage
from test_publish import LATEST, make_candidates


COUNTS = {"prompt_tokens": 100, "completion_tokens": 20, "total_tokens": 120,
          "prompt_cache_hit_tokens": 60, "prompt_cache_miss_tokens": 40}
FRIDAY = datetime(2026, 11, 20, 1, tzinfo=UTC)


class UsageClock(datetime):
    current = FRIDAY

    @classmethod
    def now(cls, tz=None):
        return cls.current.astimezone(tz) if tz else cls.current.replace(tzinfo=None)


def reply(content=None, *, usage=COUNTS, model="deepseek-flash"):
    envelope = completion(fixture("reply.json") if content is None else content).json()
    envelope.update(usage=usage, model=model, id="82e8f9de-f2da-4c78-a2de-cfc634bbd44e")
    return httpx.Response(200, json=envelope)


class DeepSeekUsageTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        self.workflow = DraftWorkflow(root / "brief.sqlite3", root / "public" / "index.html")
        self.day = str(LATEST)
        UsageClock.current = FRIDAY
        fixture_settings(self.workflow.db_path)
        for mock in (patch.dict(os.environ, {"DEEPSEEK_MODEL": ""}),
                     patch("ai_signal.deepseek_usage.datetime", UsageClock),
                     patch("ai_signal.collection_http.sleep"),
                     redirect_stdout(io.StringIO())):
            self.enterContext(mock)
        self.collect = self.enterContext(patch("ai_signal.production.collect", side_effect=make_candidates))
        with closing(sqlite3.connect(self.workflow.db_path)) as db:
            initialize(db)

    def transport(self, respond):
        client = httpx.Client
        return patch("ai_signal.analysis.httpx.Client", side_effect=lambda **options: client(
            transport=httpx.MockTransport(respond), **options))

    def read(self):
        task = self.workflow.get_task(LATEST)
        with self.workflow.read_database() as db:
            return edition_usage(db, self.day, task, published=self.workflow.output.exists())

    def test_manual_timeout_validation_failure_and_explicit_model_retry(self):
        invalid = fixture("reply.json")
        invalid["sections"]["github"]["items"][0]["source_ids"] = ["politics:wrong"]
        models = []

        def respond(request):
            models.append(json.loads(request.content)["model"])
            if len(models) == 1:
                raise httpx.ReadTimeout(KEY)
            return reply(invalid) if len(models) == 2 else reply(model=models[-1])

        with self.transport(respond):
            self.workflow.submit_action(LATEST, "start", model="deepseek-flash")
            self.assertTrue(self.workflow.process_next())
            failed = self.workflow.get_task(LATEST)
            self.assertEqual(failed["error"], "analysis_validation_failed")
            self.assertEqual([row["status"] for row in self.read()["requests"]], ["timeout", "response"])
            UsageClock.current = FRIDAY + timedelta(days=2)
            self.workflow.submit_action(LATEST, "retry", attempt_count=len(failed["attempts"]), model="deepseek-v4-pro")
            with patch("ai_signal.draft_workflow.write_text_atomically", side_effect=OSError("test validate")):
                self.assertTrue(self.workflow.process_next())
            validation = self.workflow.get_task(LATEST)
            self.assertEqual(validation["current_stage"], "validate")
            self.workflow.submit_action(LATEST, "retry", attempt_count=len(validation["attempts"]))
            self.assertTrue(self.workflow.process_next())
            self.assertEqual(self.workflow.get_task(LATEST)["status"], "ready_for_review")
            self.workflow.run_task(LATEST)
        self.collect.assert_called_once()
        self.assertEqual(models, ["deepseek-flash", "deepseek-flash", "deepseek-v4-pro"])
        summary = self.read()
        self.assertEqual((summary["known"], summary["pending"], summary["history"]), (2, 1, []))
        self.assertEqual(summary["totals"], {"prompt_tokens": 200, "completion_tokens": 40, "total_tokens": 240})
        self.assertNotIn(KEY, json.dumps(summary))

    def test_automatic_429_and_local_finish_retry_survive_publish_snapshot(self):
        sent = []
        finish = RequestLedger._finish
        writes = []

        def respond(request):
            sent.append(request)
            return (httpx.Response(429, headers={"Retry-After": "0"},
                                   json={"error": KEY, "usage": {"total_tokens": 7}})
                    if len(sent) == 1 else reply())

        def busy_once(ledger, request_id, status, *fields):
            writes.append((request_id, status))
            if status == "response" and writes.count((request_id, status)) == 1:
                raise sqlite3.OperationalError(KEY)
            return finish(ledger, request_id, status, *fields)

        with self.transport(respond), patch.object(RequestLedger, "_finish", busy_once):
            publish(LATEST, self.workflow.db_path, self.workflow.output)
            publish(LATEST, self.workflow.db_path, self.workflow.output)
            publish(LATEST, self.workflow.db_path, self.workflow.output, refresh_page=True)
        self.assertEqual(len(sent), 2)
        self.assertEqual(writes[-2], writes[-1])
        rows = self.read()["requests"]
        self.assertEqual([(row["initiated_by"], row["http_status"]) for row in rows], [("automatic", 429), ("automatic", 200)])
        with self.workflow.read_database() as db:
            stage = db.execute("SELECT id FROM production_attempts WHERE edition_date = ? AND stage = 'analyze'",
                               (self.day,)).fetchone()
        self.assertEqual([row["attempt_id"] for row in rows], [stage["id"], stage["id"]])
        self.assertEqual([row["usage"]["total_tokens"] for row in rows], [7, 120])
        self.assertEqual(self.read()["totals"]["total_tokens"], 127)
        snapshot = self.workflow.db_path.parent / "backups" / self.day
        self.assertEqual(verify_snapshot(snapshot), read_marker(self.workflow.output))
        restored_path = self.workflow.db_path.with_name("restored.sqlite3")
        copyfile(snapshot / "ai_signal.sqlite3", restored_path)
        with closing(sqlite3.connect(restored_path)) as restored:
            initialize(restored)
            self.assertEqual(edition_usage(restored, self.day, None, published=True)["requests"], rows)
        self.assertNotIn("本期 AI 用量", self.workflow.output.read_text(encoding="utf-8"))

    def test_request_write_failures_and_restart(self):
        calls = []
        def respond(request):
            calls.append(request)
            return reply()

        with closing(sqlite3.connect(self.workflow.db_path)) as db, db:
            db.execute("CREATE TRIGGER block_usage BEFORE INSERT ON deepseek_requests "
                       "BEGIN SELECT RAISE(ABORT, 'test'); END")
        with self.transport(respond):
            self.workflow.submit_action(LATEST, "start")
            self.workflow.process_next()
            task = self.workflow.get_task(LATEST)
            self.assertEqual(task["error"], "analysis_request_record_failed")
            self.assertFalse(calls)
            self.assertFalse(self.read()["requests"])
            with closing(sqlite3.connect(self.workflow.db_path)) as db, db:
                db.execute("DROP TRIGGER block_usage")
            self.workflow.submit_action(LATEST, "retry", attempt_count=len(task["attempts"]))
            stderr = io.StringIO()
            with (patch.object(RequestLedger, "_finish", side_effect=sqlite3.OperationalError(KEY)) as finish,
                  redirect_stderr(stderr)):
                self.workflow.process_next()
            self.assertEqual(finish.call_count, 3)
            self.assertNotIn(KEY, stderr.getvalue())
            self.workflow = DraftWorkflow(self.workflow.db_path, self.workflow.output)
            self.assertEqual(self.workflow.get_task(LATEST)["status"], "ready_for_review")
            self.assertFalse(self.workflow.process_next())
        self.assertEqual(len(calls), 1)
        summary = self.read()
        self.assertEqual(summary["requests"][0]["status"], "pending")
        self.assertEqual(summary["pending"], 1)
        self.assertEqual(summary["history"], [])

    def test_additive_upgrade_preserves_legacy_attempt_and_excludes_revalidation(self):
        with patch("ai_signal.production.analyze", side_effect=make_draft_with_usage):
            with patch("ai_signal.draft_workflow.write_text_atomically", side_effect=OSError("test validate")):
                self.workflow.run_task(LATEST)
            self.workflow.retry_task(LATEST)
        with closing(sqlite3.connect(self.workflow.db_path)) as db:
            db.executescript("DROP TABLE deepseek_requests; DROP TABLE deepseek_price_versions; DROP TABLE deepseek_pricing_calendar;")
            initialize(db)
            initialize(db)
        task = self.workflow.get_task(LATEST)
        self.assertEqual(task["status"], "ready_for_review")
        self.assertIn("reused", [row["status"] for row in task["attempts"]])
        self.assertEqual(self.read()["history_totals"]["total_tokens"], 35)
        self.workflow.submit_action(LATEST, "regenerate", version=1, model="deepseek-v4-pro")
        with self.transport(lambda request: reply(model=json.loads(request.content)["model"])):
            self.workflow.process_next()
        mixed = self.read()
        self.assertEqual(mixed["totals"]["total_tokens"], 120)
        self.assertEqual(mixed["history_totals"]["total_tokens"], 35)
        self.assertEqual(len(mixed["history"]), 1)

    def test_reopen_after_transport_interruption_keeps_pending_request(self):
        def interrupted(_request):
            raise SystemExit(23)

        self.workflow.submit_action(LATEST, "start")
        with self.transport(interrupted), self.assertRaises(SystemExit):
            self.workflow.process_next()
        before, = self.read()["requests"]
        self.workflow = DraftWorkflow(self.workflow.db_path, self.workflow.output)
        self.assertTrue(self.workflow.process_next())
        task = self.workflow.get_task(LATEST)
        self.assertEqual(task["status"], "interrupted")
        self.workflow.submit_action(LATEST, "retry", attempt_count=len(task["attempts"]))
        with self.transport(lambda _: reply()):
            self.assertTrue(self.workflow.process_next())
        rows = self.read()["requests"]
        self.assertEqual(rows[0], before)
        self.assertEqual([row["status"] for row in rows], ["pending", "response"])
        self.assertNotEqual(rows[0]["id"], rows[1]["id"])
        self.collect.assert_called_once()

    def test_legacy_prices_are_ignored_and_preserved_and_zero_is_known(self):
        with closing(sqlite3.connect(self.workflow.db_path)) as db:
            initialize(db)
            with db:
                TaskRecords(db, self.day).create("manual")
                db.execute("INSERT INTO deepseek_price_versions VALUES "
                           "(1, 'deepseek-flash', 'USD', 'old', NULL, 'old', 'old', 'legacy-url', '[]', '[]')")
            ledger = RequestLedger(db, self.day, "manual", None)
            first = ledger.begin("deepseek-flash", KEY)
            ledger.finish(first, "response", KEY, envelope={"usage": dict.fromkeys(COUNTS, 0)})
            with db:
                db.execute("UPDATE deepseek_requests SET price_version_id = 1, cost_min = '0.01', "
                           "cost_max = '0.02' WHERE id = ?", (first,))
            second = ledger.begin("deepseek-flash", KEY)
            ledger.finish(second, "timeout", KEY)
            initialize(db)
            summary = edition_usage(db, self.day, None, published=False)
            self.assertEqual(summary["totals"], dict.fromkeys(("prompt_tokens", "completion_tokens", "total_tokens"), 0))
            self.assertEqual((summary["known"], summary["pending"]), (1, 1))
            self.assertEqual(summary["requests"][1]["usage"], {})
            self.assertFalse({"cost_min", "cost_max", "price_version_id", "currency"} & summary["requests"][0].keys())
            self.assertNotIn("costs", summary)
            self.assertEqual([tuple(row) for row in db.execute(
                "SELECT price_version_id, cost_min, cost_max FROM deepseek_requests ORDER BY rowid"
            )], [(1, "0.01", "0.02"), (None, None, None)])

    def test_token_derivation_and_inconsistent_counts(self):
        with closing(sqlite3.connect(self.workflow.db_path)) as db:
            initialize(db)
            with db:
                TaskRecords(db, self.day).create("manual")
            ledger = RequestLedger(db, self.day, "manual", None)
            for usage in ({"prompt_tokens": 100, "completion_tokens": 20},
                          {"prompt_tokens": 100, "completion_tokens": 20, "prompt_cache_hit_tokens": 60},
                          {**COUNTS, "total_tokens": 1}):
                request = ledger.begin("deepseek-flash", KEY)
                ledger.finish(request, "response", KEY, envelope={"usage": usage})
            summary = edition_usage(db, self.day, None, published=False)
            incomplete, derived, inconsistent = summary["requests"]
            self.assertNotIn("prompt_cache_hit_tokens", incomplete["usage"])
            self.assertEqual(derived["usage"]["prompt_cache_miss_tokens"], 40)
            self.assertEqual(derived["usage"]["total_tokens"], 120)
            self.assertFalse(inconsistent["consistent"])
            self.assertEqual(summary["totals"]["total_tokens"], 240)

    def test_reported_models_preserve_usage_and_redact_unknown_identifiers(self):
        cases = (
            ({"model": "deepseek-unmapped"}, True, None),
            ({"model": KEY}, True, None),
            ({"model": None}, True, None),
            ({"model": "deepseek-v4-pro"}, True, "deepseek-v4-pro"),
            ({"model": "deepseek-v4-flash"}, True, "deepseek-v4-flash"),
            ({}, False, None),
        )
        with closing(sqlite3.connect(self.workflow.db_path)) as db:
            db.execute("ALTER TABLE deepseek_requests DROP COLUMN response_model_reported")
            initialize(db)
            with db:
                TaskRecords(db, self.day).create("manual")
            ledger = RequestLedger(db, self.day, "manual", None)
            for envelope, _, _ in cases:
                request = ledger.begin("deepseek-flash", KEY)
                ledger.finish(request, "response", KEY, envelope={**envelope, "usage": COUNTS})
            result = edition_usage(db, self.day, None, published=False)
        for row, (envelope, reported, model) in zip(result["requests"], cases, strict=True):
            with self.subTest(envelope=envelope):
                self.assertIs(row["response_model_reported"], reported)
                self.assertEqual(row["response_model"], model)
                self.assertEqual(row["usage"], COUNTS)
        self.assertEqual((result["known"], result["pending"]), (6, 0))
        self.assertNotIn(KEY.encode(), self.workflow.db_path.read_bytes())

    def test_partial_history_keeps_35_tokens_and_flags_missing_usage(self):
        with closing(sqlite3.connect(self.workflow.db_path)) as db:
            initialize(db)
            records = TaskRecords(db, self.day)
            with db:
                records.create("manual")
            records.start("analyze", None)
            records.stop("analyze", "failed", "analysis_invalid_response", summary={"attempts": 1, "usage": None})
        with patch("ai_signal.production.analyze", side_effect=make_draft_with_usage):
            self.workflow.retry_task(LATEST)
        summary = self.read()
        self.assertEqual(summary["history_totals"]["total_tokens"], 35)
        self.assertEqual(len(summary["history"]), 1)
        self.assertTrue(summary["history_incomplete"])
        self.assertFalse(summary["history_unknown"])
        self.assertFalse(summary["requests"])
