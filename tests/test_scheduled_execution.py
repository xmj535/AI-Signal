import io
import json
import os
import unittest
from contextlib import redirect_stdout
from datetime import date, timedelta
from pathlib import Path
from shutil import copyfile
from subprocess import CompletedProcess
from tempfile import TemporaryDirectory
from time import monotonic, sleep
from unittest.mock import patch

import httpx

from ai_signal.analysis import analyze
from ai_signal.automatic_stages import owned_automatic_directory
from ai_signal.brief import utc_text
from ai_signal.collection import collect
from ai_signal.collection_diagnostics import collection_progress
from ai_signal.collection_http import Budget, CollectionError
from ai_signal.draft_workflow import ActionConflict
from ai_signal.production import read_publication_draft
from ai_signal.publication_files import BACKUP_LIMIT, PublicationBusy, backup_published, publication_locks, read_marker, verify_snapshot
from ai_signal.publish import publish
from ai_signal.scheduled_execution import ScheduledExecution
from test_analysis import KEY, USAGE, completion, fixture, fixture_settings
from test_collection import archive_bytes
from test_publish import make_candidates, make_draft, selection_fixture
from test_scheduled_publication import PublicationClock, beijing
from test_workbench import create_app


DAY = date(2026, 11, 20)
EARLIER = date(2026, 11, 19)
LATER = date(2026, 11, 22)


class ScheduledExecutionTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        self.db = root / "live.sqlite3"
        self.output = root / "public" / "index.html"
        self.backups = root / "backups"
        self.now = beijing("2026-11-20T08:14")
        self.service = self.open()
        self.workflow = self.service.workflow
        self.collect = self.enterContext(patch("ai_signal.production.collect", side_effect=make_candidates))
        self.analyze = self.enterContext(patch("ai_signal.production.analyze", side_effect=make_draft))
        for module in ("draft_workflow", "publish", "task_records"):
            self.enterContext(patch(f"ai_signal.{module}.datetime", PublicationClock))
        self.enterContext(patch.dict(os.environ, {"DEEPSEEK_MODEL": ""}))
        self.enterContext(redirect_stdout(io.StringIO()))
        self.service.save_schedule(True, "08:15")

    def open(self, db=None, output=None):
        service = ScheduledExecution(db or self.db, output or self.output, clock=lambda: self.now)
        service.initialize_storage()
        fixture_settings(service.workflow.db_path)
        return service

    @unittest.skipUnless(create_app, "需要安装 workbench 可选依赖")
    def test_collection_failure_has_same_diagnostics_for_all_entrypoints(self):
        secret = "http://credential@private-proxy.example"

        def unavailable(*_):
            collection_progress(expected_hours=24, validated_hours=23, attempts=26, failed_hours=[
                {"hour": "2026-11-19-23", "attempts": 3, "error": "archive_missing"},
            ])
            raise CollectionError(secret, code="archive_missing")

        with patch("ai_signal.collection.collect_archives", side_effect=unavailable), patch(
            "ai_signal.collection.shutil.which", return_value="fixture-curl"
        ):
            self.collect.side_effect = collect
            for mode in ("manual", "cli", "schedule"):
                with self.subTest(mode=mode):
                    directory = self.db.parent / mode
                    self.now = beijing("2026-11-20T08:14")
                    service = self.open(directory / "work.sqlite3", directory / "public" / "index.html")
                    workflow = service.workflow
                    service.save_schedule(True, "08:15")
                    self.now = beijing("2026-11-20T08:30")
                    if mode == "manual":
                        workflow.submit_action(DAY, "start")
                        workflow.process_next()
                    elif mode == "cli":
                        with self.assertRaises(ValueError):
                            publish(DAY, workflow.db_path, workflow.output)
                    else:
                        self.assertTrue(service.process_next())
                        record = service.run_history()[0].attempts[0]
                        self.assertEqual((record.failure_stage, record.reason), ("collect", "archive_missing"))
                        client = self.schedule_client(service)
                        self.assertIn("小时档案缺失", client.get("/settings/schedule").text)
                    report = workflow.get_task(DAY)
                    attempt, = report["attempts"]
                    self.assertEqual((attempt["status"], attempt["error"]), ("failed", "archive_missing"))
                    details = attempt["summary"]["collection"]["archive"]
                    self.assertEqual((details["validated_hours"], details["attempts"]), (23, 26))
                    self.assertNotIn(secret, repr(report))
                    self.assertFalse(workflow.output.exists())
            self.analyze.assert_not_called()

    @unittest.skipUnless(create_app, "需要安装 workbench 可选依赖")
    def test_curl_http_200_timeout_reaches_scheduled_history_and_detail(self):
        failed_hour = "2026-11-19-23"
        private = "http://credential@private-proxy.example"

        def curl(args, **_):
            target = Path(args[args.index("--output") + 1])
            if args[-1].endswith(f"/{failed_hour}.json.gz"):
                target.write_bytes(b"partial archive")
                return CompletedProcess(args, 28, stdout="200", stderr=private)
            target.write_bytes(archive_bytes({"type": "PushEvent"}))
            return CompletedProcess(args, 0, stdout="200", stderr="")

        self.collect.side_effect = collect
        key = self.due()
        with (patch("ai_signal.collection.shutil.which", return_value="fixture-curl"),
              patch("ai_signal.archive.subprocess.run", side_effect=curl),
              patch.object(Budget, "wait", return_value=True) as wait):
            self.assertTrue(self.service.process_next())
        self.assertEqual([call.args[0] for call in wait.call_args_list], [0, 5, 15, 45, 90, 180])
        run, = self.run_for(key).attempts
        self.assertEqual((run.status, run.failure_stage, run.reason), ("failed", "collect", "archive_timeout"))
        task = self.workflow.get_task(DAY)
        stage, = task["attempts"]
        self.assertEqual((stage["status"], stage["error"]), ("failed", "archive_timeout"))
        archive = stage["summary"]["collection"]["archive"]
        self.assertEqual((archive["validated_hours"], archive["attempts"]), (23, 29))
        self.assertEqual(archive["failed_hours"], [{"hour": failed_hour, "attempts": 6, "error": "archive_timeout"}])

        client = self.schedule_client()
        detail = client.get(f"/issues/{DAY}").text
        history = client.get("/settings/schedule").text
        for page in (detail, history):
            self.assertIn("GH Archive 下载超时。请检查网络后重试。", page)
            self.assertNotIn(private, page)
        self.assertIn(f"{failed_hour} UTC · 6 次", detail)
        self.assertNotIn(private, repr(task))
        self.analyze.assert_not_called()
        with self.workflow.read_database() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM deepseek_requests").fetchone()[0], 0)
        self.assertFalse(self.output.exists())
        self.assertFalse((self.backups / str(DAY)).exists())

    @unittest.skipUnless(create_app, "需要安装 workbench 可选依赖")
    def test_candidate_directory_collision_reaches_scheduled_history_and_detail(self):
        publish(EARLIER, self.db, self.output)
        previous_page = self.output.read_bytes()
        previous_snapshot = self.snapshot_bytes(EARLIER)
        with self.workflow.read_database() as db:
            blocked = self.db.parent / owned_automatic_directory(db, self.db.name, str(DAY))
        blocked.parent.mkdir(parents=True, exist_ok=True)
        blocked.write_bytes(b"file occupying the edition directory")
        self.collect.side_effect = collect
        self.analyze.reset_mock()
        key = self.due()
        with patch("ai_signal.collection.collect_archives") as archives:
            self.assertTrue(self.service.process_next())
        archives.assert_not_called()
        run, = self.run_for(key).attempts
        self.assertEqual((run.status, run.failure_stage, run.reason), ("failed", "collect", "collection_output"))
        stage, = self.workflow.get_task(DAY)["attempts"]
        self.assertEqual((stage["status"], stage["error"]), ("failed", "collection_output"))

        client = self.schedule_client()
        for path in (f"/issues/{DAY}", "/settings/schedule"):
            page = client.get(path)
            self.assertEqual(page.status_code, 200)
            self.assertIn("候选文件无法写入。请检查运行目录和磁盘空间。", page.text)
            self.assertNotIn(str(blocked), page.text)
        self.analyze.assert_not_called()
        with self.workflow.read_database() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM deepseek_requests WHERE edition_date = ?",
                                        (str(DAY),)).fetchone()[0], 0)
            self.assertIsNone(db.execute("SELECT 1 FROM editions WHERE edition_date = ?", (str(DAY),)).fetchone())
        self.assertEqual(blocked.read_bytes(), b"file occupying the edition directory")
        self.assertEqual(self.output.read_bytes(), previous_page)
        self.assertEqual(self.snapshot_bytes(EARLIER), previous_snapshot)
        self.assertFalse((self.backups / str(DAY)).exists())

    def test_scheduled_stage_attempts_use_clock_and_never_create_manual_versions(self):
        seen = {}

        def checkpoint(stage):
            report = self.workflow.get_task(DAY)
            latest = report["attempts"][-1]
            self.assertEqual((report["automatic_stage"], latest["stage"], latest["status"]),
                             (stage, stage, "running"))
            self.assertEqual(latest["started_at_utc"], utc_text(self.now))
            self.assertIsNone(latest["finished_at_utc"])
            self.assertEqual(report["draft_version"], 0)
            seen[stage] = latest["publication_token"]
            self.now += timedelta(seconds=5)

        def gather(day, output, *, settings=None):
            checkpoint("collect")
            make_candidates(day, output)

        def organize(candidates, output, **options):
            checkpoint("analyze")
            make_draft(candidates, output, **options)

        def validate(*args):
            checkpoint("validate")
            return read_publication_draft(*args)

        self.collect.side_effect = gather
        self.analyze.side_effect = organize
        key = self.due()
        with patch("ai_signal.production.read_publication_draft", side_effect=validate):
            self.assertTrue(self.service.process_next())
        self.assertEqual(set(seen), {"collect", "analyze", "validate"})
        self.assertEqual(len(set(seen.values())), 1)
        report = self.workflow.get_task(DAY)
        self.assertEqual(report["draft_version"], 0)
        self.assertEqual(report["automatic_status"], "published")
        self.assertEqual([a["status"] for a in report["attempts"]], ["success"] * 3)
        self.assertEqual([a["finished_at_utc"] for a in report["attempts"]],
                         [utc_text(beijing("2026-11-20T08:30") + timedelta(seconds=s)) for s in (5, 10, 15)])
        self.assertEqual(self.run_for(key).attempts[0].status, "published")

    def test_stage_link_migration_preserves_existing_manual_attempts(self):
        self.workflow.run_task(DAY)
        old = self.workflow.get_task(DAY)
        self.assertEqual(old["draft_version"], 1)
        with self.workflow._write_database() as db, db:
            db.execute("ALTER TABLE production_attempts DROP COLUMN publication_token")
        reopened = self.open().workflow
        self.assertEqual(reopened.get_task(DAY), old)
        self.assertTrue(reopened.read_draft(DAY, 1).items)
        self.collect.assert_called_once()
        self.analyze.assert_called_once()

    @unittest.skipUnless(create_app, "需要安装 workbench 可选依赖")
    def test_selection_counts_for_scheduled_cli_manual_and_legacy_editions(self):
        day = date(2026, 11, 25)
        candidates, reply = selection_fixture()

        def gather(edition, output, *, settings=None):
            payload = json.dumps(candidates).replace("2026-11-19", "2026-11-24").replace("2026-11-20", str(edition))
            output.parent.mkdir(parents=True, exist_ok=True)
            output.write_text(payload, encoding="utf-8")

        self.collect.side_effect = gather
        self.analyze.side_effect = lambda candidates, output, **kw: make_draft(candidates, output, reply, **kw)
        for mode in ("scheduled", "cli", "manual"):
            with self.subTest(mode=mode):
                root = self.db.parent / mode
                self.now = beijing("2026-11-25T08:14")
                service = self.open(root / "live.sqlite3", root / "public" / "index.html")
                service.save_schedule(True, "08:15")
                self.now = beijing("2026-11-25T08:30")
                workflow = service.workflow
                with patch("ai_signal.publish.datetime", wraps=PublicationClock) as fixed:
                    fixed.now.return_value = self.now
                    if mode == "scheduled":
                        self.assertTrue(service.process_next())
                    elif mode == "cli":
                        publish(day, workflow.db_path, workflow.output)
                    else:
                        with patch("ai_signal.draft_workflow.datetime", fixed):
                            workflow.run_task(day)
                client = self.schedule_client(service)
                status = client.get(f"/issues/{day}/status").json
                self.assertEqual(status["status"], "ready_for_review" if mode == "manual" else "published")
                self.assertEqual(status["version"], int(mode == "manual"))
                counts = status["selection"]
                self.assertEqual(counts["totals"], {"selected": 9, "candidates": 68})
                self.assertEqual(counts["sections"], {
                    name: {"selected": 3, "candidates": available}
                    for name, available in (("github", 5), ("politics", 44), ("technology", 19))
                })
                self.assertRegex(client.get("/").text, r'9 <span class="pipeline-total">/ 68')
                for available in (5, 44, 19):
                    self.assertIn(f'{available}</td><td class="emphasis mono">3</td>', client.get(f"/issues/{day}").text)
                if mode == "cli":
                    later = day + timedelta(days=1)
                    with (patch("ai_signal.publish.datetime") as fixed,
                          patch("ai_signal.production.collect", side_effect=make_candidates),
                          patch("ai_signal.production.analyze", side_effect=make_draft)):
                        fixed.now.return_value = self.now + timedelta(days=1)
                        publish(later, workflow.db_path, workflow.output)
                    with workflow._write_database() as db, db:
                        db.execute("UPDATE production_tasks SET collect_attempt_id = NULL, validate_attempt_id = NULL "
                                   "WHERE edition_date = ?", (str(day),))
                        db.execute("DELETE FROM section_status WHERE edition_date = ?", (str(day),))
                        db.execute("DELETE FROM item_sources WHERE item_id IN "
                                   "(SELECT id FROM items WHERE edition_date = ? AND section = 'technology')", (str(day),))
                        db.execute("DELETE FROM items WHERE edition_date = ? AND section = 'technology'", (str(day),))
                    status = client.get(f"/issues/{day}/status").json
                    self.assertEqual(status["selection"]["totals"], {"selected": 6, "candidates": None})
                    self.assertEqual(status["selection"]["sections"]["technology"], {"selected": 0, "candidates": None})
                    self.assertIn('—</td><td class="emphasis mono">0</td>', client.get(f"/issues/{day}").text)

    @unittest.skipUnless(create_app, "需要安装 workbench 可选依赖")
    def test_automatic_retry_does_not_display_previous_validation_as_current(self):
        key = self.due()
        client = self.schedule_client()
        status_url = f"/issues/{DAY}/status"
        with patch("ai_signal.publish.save_edition", side_effect=OSError("store fixture")):
            self.assertTrue(self.service.process_next())
        self.assertEqual(client.get(status_url).json["selection"]["totals"]["selected"], 3)
        self.assertEqual(self.service.submit_retry(key, 1, action="retry"), 2)
        self.assertEqual(client.get(status_url).json["selection"]["totals"], {"selected": None, "candidates": 4})

        def fail_validation(*args):
            current = client.get(status_url).json
            if current["stage"] != "validate":
                return read_publication_draft(*args)
            self.assertIsNone(current["selection"]["totals"]["selected"])
            raise ValueError("validation fixture")

        with patch("ai_signal.production.read_publication_draft", side_effect=fail_validation):
            self.assertTrue(self.service.process_next())
        self.assertEqual(self.run_for(key).attempts[-1].failure_stage, "validate")
        issue = client.get(status_url).json
        self.assertIsNone(issue["selection"]["totals"]["selected"])
        self.assertEqual([attempt["status"] for attempt in issue["attempts"] if attempt["stage"] == "validate"],
                         ["success", "failed"])
        self.assertEqual(self.service.submit_retry(key, 2, action="retry"), 3)
        self.assertTrue(self.service.process_next())
        self.assertEqual(client.get(status_url).json["selection"]["totals"]["selected"], 3)
        self.analyze.assert_called_once()

    def due(self):
        self.now = beijing("2026-11-20T08:30")
        return self.service.poll().scheduled_at_utc

    def run_for(self, key):
        return self.service.get_run(key)

    def snapshot_bytes(self, day):
        snapshot = self.backups / str(day)
        return {path.name: path.read_bytes() for path in snapshot.iterdir()}

    def restore_copy(self, name, source=None):
        source = source or self.service
        root = self.db.parent / name
        with source.workflow._write_database() as db:
            snapshot = backup_published(
                db, source.workflow.output, root / "snapshot", read_marker(source.workflow.output),
            )
        output = root / "public" / "index.html"
        output.parent.mkdir(parents=True)
        database = root / "live.sqlite3"
        copyfile(snapshot / "ai_signal.sqlite3", database)
        copyfile(snapshot / "index.html", output)
        return self.open(database, output)

    def transport(self, respond):
        client = httpx.Client
        return patch("ai_signal.analysis.httpx.Client", side_effect=lambda **options: client(
            transport=httpx.MockTransport(respond), **options,
        ))

    def schedule_client(self, service=None):
        service = service or self.service
        app = create_app(service.workflow, schedule_clock=lambda: self.now)
        app.testing = True
        client = app.test_client()
        self.assertEqual(client.get("/settings/schedule").status_code, 200)
        return client

    def schedule_form(self, client, path="/settings/schedule", **fields):
        with client.session_transaction() as session:
            csrf = session["csrf"]
        return client.post(path, data={"csrf": csrf, **fields})

    @unittest.skipUnless(create_app, "需要安装 workbench 可选依赖")
    def test_schedule_page_read_only_plan_validation_and_cutoff_preview(self):
        self.service.save_schedule(False, "08:15")
        self.now = beijing("2026-11-20T07:45")
        client = self.schedule_client()
        page = client.get("/settings/schedule")
        for message in ("已停用", "暂无运行记录", "08:15", 'aria-current="page" aria-label="定时发布"'):
            self.assertIn(message, page.text)
        self.assertEqual(client.post("/settings/schedule", data={"enabled": "1", "local_time": "07:59"}).status_code, 403)
        rejected = self.schedule_form(client, enabled="1", hour="27", minute="61")
        self.assertEqual(rejected.status_code, 400)
        self.assertIn('value="27"', rejected.text)
        self.assertIn('value="61"', rejected.text)
        self.assertIn('aria-invalid="true" autofocus', rejected.text)
        self.assertFalse(self.service.get_schedule().enabled)
        before_preview = self.db.read_bytes()
        for start, edition in (("07:59", "2026-11-19"), ("08:00", "2026-11-20")):
            preview = client.get("/settings/schedule/preview", query_string={"time": start})
            self.assertEqual(preview.json, {"date": "2026-11-20", "edition": edition})
        self.assertEqual(client.get("/settings/schedule/preview?time=24:00").status_code, 400)
        self.assertEqual(self.db.read_bytes(), before_preview)
        self.assertEqual(self.service.run_history(), [])
        for start, edition in (("07:59", "2026-11-19"), ("08:00", "2026-11-20")):
            hour, minute = start.split(":")
            saved = self.schedule_form(client, enabled="1", hour=hour, minute=minute)
            self.assertEqual((saved.status_code, saved.location), (303, "/settings/schedule"))
            markup = client.get(saved.location).text
            self.assertIn("每日计划已保存", markup)
            self.assertIn(f"2026-11-20 {start}", markup)
            self.assertIn(f'datetime="{edition}"', markup)
        self.now = beijing("2026-11-20T08:30")
        before = self.db.read_bytes()
        self.assertEqual(client.get("/settings/schedule/preview?time=07:59").json,
                         {"date": "2026-11-21", "edition": "2026-11-20"})
        self.assertIn("暂无运行记录", client.get("/settings/schedule").text)
        self.assertEqual(self.db.read_bytes(), before)
        self.assertFalse(self.output.exists())
        self.assertEqual(self.service.run_history(), [])
        self.assertEqual(self.schedule_form(client, local_time="08:00").status_code, 303)
        self.assertFalse(self.service.get_schedule().enabled)

    @unittest.skipUnless(create_app, "需要安装 workbench 可选依赖")
    def test_schedule_form_validates_raw_time_segments_before_padding(self):
        client = self.schedule_client()
        saved = self.service.get_schedule()
        for hour, minute in (("1e1", "46"), ("8.0", "12"), ("-0", "12"), ("09", "1e1"),
                             ("09", "8.0"), ("09", "-0"), ("24", "12"), ("09", "60"), ("０９", "12")):
            with self.subTest(hour=hour, minute=minute):
                response = self.schedule_form(client, enabled="0", hour=hour, minute=minute)
                self.assertEqual(response.status_code, 400)
                self.assertIn('id="schedule-error"', response.text)
                self.assertEqual(self.service.get_schedule(), saved)
        response = self.schedule_form(client, enabled="1", hour="9", minute="6")
        self.assertEqual(response.status_code, 303)
        self.assertEqual(self.service.get_schedule().local_time, "09:06")

    @unittest.skipUnless(create_app, "需要安装 workbench 可选依赖")
    def test_schedule_history_manual_ownership_and_cli_publication(self):
        self.workflow.submit_action(DAY, "start")
        self.workflow.process_next()
        key = self.due()
        self.service.process_next()
        client = self.schedule_client()
        page = client.get("/settings/schedule").text
        self.assertIn("同期已由人工处理", page)
        self.assertIn(f'href="/issues/{DAY}"', page)
        self.assertNotIn("重试制作", page)
        self.workflow.submit_publication(DAY, 1)
        self.workflow.process_next()
        self.assertIn(read_marker(self.output).published_at, client.get("/settings/schedule").text)
        self.assertEqual(self.service.get_run(key).status, "skipped")

    @unittest.skipUnless(create_app, "需要安装 workbench 可选依赖")
    def test_schedule_history_failed_then_cli_and_backup_form(self):
        key = self.due()
        with patch("ai_signal.production.analyze", side_effect=ValueError("fixture sensitive")):
            self.service.process_next()
        client = self.schedule_client()
        failure = client.get("/settings/schedule").text
        self.assertIn("重试制作", failure)
        self.assertNotIn("fixture sensitive", failure)
        self.assertIn("本阶段执行失败", failure)
        self.assertEqual(client.post("/settings/schedule/action").status_code, 403)
        invalid = self.schedule_form(client, "/settings/schedule/action", scheduled_at_utc="invalid",
                                     version="1", action="retry")
        self.assertEqual(invalid.status_code, 400)
        publish(DAY, self.db, self.output)
        markup = client.get("/settings/schedule").text
        self.assertIn("失败", markup)
        self.assertIn(read_marker(self.output).published_at, markup)
        stale = self.schedule_form(client, "/settings/schedule/action", scheduled_at_utc=key, version=1, action="retry")
        self.assertEqual(stale.status_code, 409)
        self.assertIn("返回定时发布", stale.text)

        self.now = beijing("2026-11-22T08:30")
        key = self.service.poll().scheduled_at_utc
        with patch("ai_signal.publish.backup_published", side_effect=[self.backups / str(DAY), OSError("backup")] ):
            self.service.process_next()
        self.assertIn("补备份", client.get("/settings/schedule").text)
        original = self.output.read_bytes()
        self.analyze.reset_mock()
        request = self.schedule_form(client, "/settings/schedule/action", scheduled_at_utc=key, version=1, action="retry")
        self.assertEqual((request.status_code, request.location), (303, "/settings/schedule#schedule-history"))
        self.service.process_next()
        self.assertEqual(self.output.read_bytes(), original)
        self.assertIn("备份已完成", client.get("/settings/schedule").text)
        self.analyze.assert_not_called()

    @unittest.skipUnless(create_app, "需要安装 workbench 可选依赖")
    def test_schedule_restore_form_replay_and_new_retry(self):
        publish(EARLIER, self.db, self.output)
        key = self.due()
        self.analyze.side_effect = ValueError("fixture")
        self.service.process_next()
        self.service.submit_retry(key, 1, action="retry")
        restored = self.restore_copy("restore-web-action")
        client = self.schedule_client(restored)
        restore_action_id = restored.get_run(key).restore_action_id
        markup = client.get("/settings/schedule").text
        self.assertIn("确认恢复", markup)
        self.assertIn(f'name="action_id" value="{restore_action_id}"', markup)
        data = {"scheduled_at_utc": key, "version": 2, "action": "restore", "action_id": restore_action_id}
        wrong = self.schedule_form(client, "/settings/schedule/action", **{**data, "version": 1})
        self.assertEqual(wrong.status_code, 409)
        for _ in range(2):
            self.assertEqual(self.schedule_form(client, "/settings/schedule/action", **data).status_code, 303)
        self.assertTrue(restored.process_next())
        restarted = self.schedule_client(restored)
        self.assertEqual(self.schedule_form(restarted, "/settings/schedule/action", **data).status_code, 303)
        self.assertIn("已确认恢复（尝试 v2）", restarted.get("/settings/schedule").text)
        self.assertEqual(len(restored.get_run(key).attempts), 2)
        self.assertEqual(self.analyze.call_count, 3)
        self.assertEqual(self.schedule_form(restarted, "/settings/schedule/action", scheduled_at_utc=key,
                                            version=2, action="retry").status_code, 303)
        self.analyze.side_effect = make_draft
        self.assertTrue(restored.process_next())
        self.assertEqual(restored.get_run(key).version, 3)
        self.assertEqual(self.analyze.call_count, 4)

    @unittest.skipUnless(create_app, "需要安装 workbench 可选依赖")
    def test_worker_runs_without_browser_and_uses_fixed_model_and_window(self):
        self.workflow.set_default_model("deepseek-v4-pro")
        key = self.due()
        self.analyze.side_effect = analyze
        models = []
        app = create_app(self.workflow, schedule_clock=lambda: self.now)
        scheduler = app.extensions["scheduled_publication"]
        internal = scheduler._execute

        def change_default(*args, **options):
            self.workflow.set_default_model("deepseek-flash")
            return internal(*args, **options)

        def respond(request):
            payload = json.loads(request.content)
            models.append(payload["model"])
            self.assertEqual(self.workflow.get_task(DAY)["automatic_stage"], "analyze")
            self.workflow.submit_action(DAY, "start")
            with self.assertRaises(PublicationBusy):
                publish(DAY, self.db, self.output)
            self.now = beijing("2026-11-21T00:10")
            return completion(fixture("reply.json"))

        with self.transport(respond), patch.object(scheduler, "_execute", side_effect=change_default):
            with app.extensions["workbench_worker"]:
                deadline = monotonic() + 8
                while self.run_for(key).status != "published" and monotonic() < deadline:
                    sleep(.02)
        run = self.run_for(key)
        attempt, = run.attempts
        self.assertEqual((attempt.status, attempt.backup_status), ("published", "complete"))
        self.assertEqual((attempt.started_at_utc, attempt.finished_at_utc),
                         ("2026-11-20T00:30:00Z", "2026-11-20T16:10:00Z"))
        self.assertEqual(models, ["deepseek-v4-pro"])
        self.assertEqual(read_marker(self.output).edition_date, str(DAY))
        self.assertEqual(verify_snapshot(self.backups / str(DAY)), read_marker(self.output))
        client = app.test_client()
        issue = client.get(f"/issues/{DAY}/status").json
        self.assertEqual(issue["ai_usage"]["totals"], USAGE)
        self.assertEqual(issue["published_at"], attempt.published_at_utc)
        self.collect.assert_called_once()
        self.analyze.assert_called_once()

    def test_invalid_model_stops_before_collection_and_explicit_retry_can_fix_it(self):
        key = self.due()
        with patch.dict(os.environ, {"DEEPSEEK_MODEL": "secret-invalid/model"}):
            self.assertTrue(self.service.process_next())
        run = self.run_for(key)
        self.assertEqual((run.status, run.retry_kind, run.attempts[0].reason),
                         ("failed", "production", "deepseek_invalid_model_config"))
        self.assertNotIn("secret-invalid", repr(run))
        self.assertFalse(self.service.process_next())
        self.collect.assert_not_called()
        self.analyze.assert_not_called()
        self.assertEqual(self.service.submit_retry(key, 1, action="retry"), 2)
        self.assertTrue(self.open().process_next())
        self.assertEqual(self.run_for(key).status, "published")

    @unittest.skipUnless(create_app, "需要安装 workbench 可选依赖")
    def test_approval_priority_and_manual_ownership(self):
        self.workflow.submit_action(DAY, "start")
        self.workflow.process_next()
        self.workflow.submit_publication(DAY, 1)
        key = self.due()
        app = create_app(self.workflow, schedule_clock=lambda: self.now)
        with app.extensions["workbench_worker"]:
            deadline = monotonic() + 7
            while self.run_for(key).status == "waiting" and monotonic() < deadline:
                sleep(.02)
        self.assertEqual(self.run_for(key).trigger.reason, "already_published")
        self.assertEqual(self.workflow.get_task(DAY)["draft_version"], 1)
        with self.workflow.read_database() as db:
            receipt = db.execute("SELECT version, status FROM publication_approvals").fetchone()
            self.assertEqual(tuple(receipt), (1, "published"))
        self.collect.assert_called_once()

    def test_lock_wait_and_cli_first_preserve_cli_retry(self):
        key = self.due()
        with publication_locks(self.workflow.db_path, self.workflow.output, self.workflow.staging):
            self.assertFalse(self.service.process_next())
            self.assertEqual(self.run_for(key).status, "waiting")
        with patch("ai_signal.production.collect", side_effect=ValueError("fixture")):
            with self.assertRaisesRegex(ValueError, "collect"):
                publish(DAY, self.db, self.output)
        self.assertFalse(self.service.process_next())
        self.assertEqual(self.run_for(key).trigger.reason, "automatic_task")
        publish(DAY, self.db, self.output)
        self.assertEqual(self.run_for(key).status, "skipped")
        self.assertEqual(self.run_for(key).edition_published_at_utc, read_marker(self.output).published_at)

    def test_failed_model_retries_once_using_candidates_and_new_default(self):
        publish(EARLIER, self.db, self.output)
        old = self.output.read_bytes()
        self.collect.reset_mock()
        self.analyze.reset_mock()
        key = self.due()
        with patch("ai_signal.production.analyze", side_effect=ValueError("fixture private response")):
            self.assertTrue(self.service.process_next())
        run = self.run_for(key)
        self.assertEqual((run.status, run.attempts[0].failure_stage, run.attempts[0].reason),
                         ("failed", "analyze", "stage_failed"))
        self.assertNotIn("fixture private response", self.db.read_bytes().decode("utf-8", errors="ignore"))
        self.assertEqual(self.output.read_bytes(), old)
        self.assertFalse(self.service.process_next())
        self.workflow.set_default_model("deepseek-v4-pro")
        self.assertEqual(self.service.submit_retry(key, 1, action="retry"), 2)
        self.assertEqual(self.service.submit_retry(key, 1, action="retry"), 2)
        self.assertEqual(self.run_for(key).status, "queued")
        self.assertTrue(self.open().process_next())
        self.assertEqual([attempt.status for attempt in self.run_for(key).attempts], ["failed", "published"])
        self.assertFalse(self.service.process_next())
        self.collect.assert_called_once()
        self.assertEqual(self.analyze.call_args.kwargs["model"], "deepseek-v4-pro")

    def test_render_failure_reuses_prepared_edition_and_cli_success_keeps_failure_history(self):
        publish(EARLIER, self.db, self.output)
        old = self.output.read_bytes()
        key = self.due()
        with patch("ai_signal.publish.write_text_atomically", side_effect=OSError("fixture write")):
            self.assertTrue(self.service.process_next())
        run = self.run_for(key)
        self.assertEqual((run.status, run.attempts[0].failure_stage), ("failed", "replace"))
        self.assertEqual(self.output.read_bytes(), old)
        self.collect.reset_mock()
        self.analyze.reset_mock()
        publish(DAY, self.db, self.output)
        later = self.run_for(key)
        self.assertEqual(later.attempts, run.attempts)
        self.assertEqual(later.edition_published_at_utc, read_marker(self.output).published_at)
        self.assertIsNone(later.retry_kind)
        self.collect.assert_not_called()
        self.analyze.assert_not_called()

    def test_retry_after_store_failure_revalidates_and_reuses_analysis(self):
        key = self.due()
        with patch("ai_signal.publish.save_edition", side_effect=OSError("fixture store failure")):
            self.assertTrue(self.service.process_next())
        self.assertEqual(self.run_for(key).attempts[-1].failure_stage, "store")
        self.assertEqual(self.service.submit_retry(key, 1, action="retry"), 2)
        self.assertTrue(self.open().process_next())
        self.assertEqual(self.run_for(key).status, "published")
        self.collect.assert_called_once()
        self.analyze.assert_called_once()
        attempts = self.workflow.get_task(DAY)["attempts"]
        self.assertEqual([(a["stage"], a["status"], a["scheduled_version"]) for a in attempts], [
            ("collect", "success", 1), ("analyze", "success", 1), ("validate", "success", 1),
            ("collect", "reused", 2), ("analyze", "reused", 2), ("validate", "success", 2),
        ])

    def test_retry_replaces_invalid_analysis_and_rejects_stale_version(self):
        key = self.due()
        with patch("ai_signal.publish.save_edition", side_effect=OSError("fixture store failure")):
            self.assertTrue(self.service.process_next())
        artifact = self.analyze.call_args.args[1]
        artifact.write_text("{}", encoding="utf-8")
        self.assertEqual(self.service.submit_retry(key, 1, action="retry"), 2)
        with patch("ai_signal.production.analyze", side_effect=OSError("fixture model failure")):
            self.assertTrue(self.open().process_next())
        self.assertEqual(self.service.submit_retry(key, 2, action="retry"), 3)
        with self.assertRaises(ActionConflict):
            self.service.submit_retry(key, 1, action="retry")
        self.assertTrue(self.open().process_next())
        self.assertEqual(self.run_for(key).status, "published")
        self.collect.assert_called_once()
        self.assertEqual(self.analyze.call_count, 2)

    def test_model_interruption_restarts_into_interrupted_without_new_model_calls(self):
        key = self.due()
        self.analyze.side_effect = analyze
        self.workflow.set_default_model("deepseek-v4-pro")
        responses = iter((httpx.Response(429, headers={"Retry-After": "0"}, json={"usage": USAGE}),))

        def interrupt(_):
            response = next(responses, None)
            if response is None:
                raise SystemExit(23)
            return response

        with self.transport(interrupt), self.assertRaises(SystemExit):
            self.service.process_next()
        self.assertEqual(self.run_for(key).status, "running")
        self.analyze.reset_mock()
        self.assertFalse(self.workflow.process_next())
        self.assertTrue(self.open().process_next())
        run = self.run_for(key)
        self.assertEqual((run.status, run.retry_kind, run.attempts[0].failure_stage),
                         ("interrupted", "production", "analyze"))
        self.assertFalse(self.service.process_next())
        self.analyze.assert_not_called()
        aggregate = self.workflow.get_task(DAY)
        self.assertEqual([record["status"] for record in aggregate["attempts"]], ["success", "interrupted"])
        self.assertEqual(aggregate["attempts"][-1]["finished_at_utc"], utc_text(self.now))
        self.assertEqual(aggregate["attempts"][-1]["scheduled_version"], 1)
        with self.workflow.read_database() as db:
            self.assertEqual([row[0] for row in db.execute("SELECT status FROM deepseek_requests ORDER BY rowid")],
                             ["http_error", "pending"])

    def test_phase_one_claim_is_interrupted_without_execution(self):
        key = self.due()
        with self.service.claim(key) as claim:
            self.assertTrue(claim.newly_claimed)
        self.assertTrue(self.open().process_next())
        attempt, = self.run_for(key).attempts
        self.assertEqual((attempt.status, attempt.started_at_utc), ("interrupted", None))
        with self.assertRaises(ActionConflict):
            self.service.submit_retry(key, 0, action="retry")
        self.collect.assert_not_called()

    def test_cli_publish_after_model_interruption_keeps_scheduled_attempt_interrupted(self):
        key = self.due()
        with patch("ai_signal.production.analyze", side_effect=SystemExit(23)) as interrupted, self.assertRaises(SystemExit):
            self.service.process_next()
        interrupted.assert_called_once()
        original_run = self.run_for(key)
        self.assertEqual(original_run.status, "running")

        publish(DAY, self.db, self.output)
        marker = read_marker(self.output)
        html = self.output.read_bytes()
        snapshot = self.snapshot_bytes(DAY)
        self.assertIsNone(marker.scheduled_token)
        self.assertEqual(self.analyze.call_count, 1)
        self.assertTrue(self.open().process_next())
        recovered = self.run_for(key)
        self.assertEqual((recovered.status, recovered.attempts[0].published_at_utc), ("interrupted", None))
        self.assertEqual(recovered.attempts[0].started_at_utc, original_run.attempts[0].started_at_utc)
        self.assertEqual(recovered.edition_published_at_utc, marker.published_at)
        self.assertEqual(recovered.edition_backup_status, "complete")
        self.assertIsNone(recovered.retry_kind)
        self.assertEqual(self.output.read_bytes(), html)
        self.assertEqual(self.snapshot_bytes(DAY), snapshot)
        self.assertFalse(self.service.process_next())
        self.collect.assert_called_once()
        self.assertEqual(self.analyze.call_count, 1)

    def test_cli_page_with_same_timestamp_does_not_prove_scheduled_replacement(self):
        key = self.due()
        with patch("ai_signal.publish.write_text_atomically", side_effect=SystemExit(23)), self.assertRaises(SystemExit):
            self.service.process_next()
        self.assertFalse(self.output.exists())

        class SameClock(PublicationClock):
            @classmethod
            def now(cls, tz=None):
                return self.now.replace(tzinfo=None) if tz is None else self.now.astimezone(tz)

        with patch("ai_signal.publish.datetime", SameClock):
            publish(DAY, self.db, self.output)
        self.assertEqual(read_marker(self.output).published_at, self.run_for(key).attempts[0].started_at_utc)
        html = self.output.read_bytes()
        self.assertTrue(self.open().process_next())
        self.assertEqual(self.run_for(key).status, "interrupted")
        self.assertEqual(self.output.read_bytes(), html)
        self.analyze.assert_called_once()

    def test_restart_recovers_page_before_database_mark_and_keeps_original_time(self):
        key = self.due()
        with patch("ai_signal.publish.mark_published", side_effect=SystemExit(23)), self.assertRaises(SystemExit):
            self.service.process_next()
        published = read_marker(self.output)
        self.assertIsNotNone(published.scheduled_token)
        html = self.output.read_bytes()
        self.now = beijing("2026-11-20T09:30")
        self.assertTrue(self.open().process_next())
        run = self.run_for(key)
        self.assertEqual(run.status, "published")
        self.assertEqual((run.attempts[0].published_at_utc, run.edition_backup_status),
                         (published.published_at, "complete"))
        self.assertEqual(self.output.read_bytes(), html)
        self.assertEqual(verify_snapshot(self.backups / str(DAY)), published)
        self.assertFalse(self.service.process_next())
        self.collect.assert_called_once()
        self.analyze.assert_called_once()

    def test_restart_after_snapshot_write_uses_existing_snapshot_even_after_newer_cli_publish(self):
        key = self.due()

        def interrupt(*args):
            backup_published(*args)
            raise SystemExit(23)

        with patch("ai_signal.publish.backup_published", side_effect=interrupt), self.assertRaises(SystemExit):
            self.service.process_next()
        snapshot = self.snapshot_bytes(DAY)
        old_stamp = read_marker(self.output).published_at
        publish(LATER, self.db, self.output)
        latest = self.output.read_bytes()
        self.collect.reset_mock()
        self.analyze.reset_mock()
        self.assertTrue(self.open().process_next())
        self.assertEqual(self.run_for(key).attempts[0].published_at_utc, old_stamp)
        self.assertEqual(self.run_for(key).attempts[0].backup_status, "complete")
        self.assertEqual(self.snapshot_bytes(DAY), snapshot)
        self.assertEqual(self.output.read_bytes(), latest)
        self.collect.assert_not_called()
        self.analyze.assert_not_called()

    def test_pruned_snapshot_keeps_verified_historical_backup_result(self):
        key = self.due()
        with patch.object(self.service, "_finish", side_effect=SystemExit(23)), self.assertRaises(SystemExit):
            self.service.process_next()
        original = read_marker(self.output)
        running = self.run_for(key)
        self.assertEqual(running.status, "running")
        self.assertEqual(running.attempts[0].backup_status, "complete")
        self.assertEqual(verify_snapshot(self.backups / str(DAY)), original)

        class LaterClock(PublicationClock):
            @classmethod
            def now(cls, tz=None):
                fixed = beijing("2026-11-30T12:00")
                return fixed.replace(tzinfo=None) if tz is None else fixed.astimezone(tz)

        with patch("ai_signal.publish.datetime", LaterClock):
            for day in range(22, 22 + BACKUP_LIMIT):
                publish(date(2026, 11, day), self.db, self.output)
        self.assertFalse((self.backups / str(DAY)).exists())
        html = self.output.read_bytes()
        calls = (self.collect.call_count, self.analyze.call_count)
        self.assertTrue(self.open().process_next())
        run = self.run_for(key)
        self.assertEqual((run.status, run.attempts[0].backup_status, run.attempts[0].published_at_utc),
                         ("published", "complete", original.published_at))
        self.assertEqual(run.edition_published_at_utc, original.published_at)
        self.assertEqual(run.edition_backup_status, "complete")
        self.assertFalse(run.snapshot_exists)
        self.assertEqual(self.output.read_bytes(), html)
        self.assertFalse((self.backups / str(DAY)).exists())
        self.assertEqual((self.collect.call_count, self.analyze.call_count), calls)

    def test_current_damaged_snapshot_is_diagnosed_even_with_completion_receipt(self):
        key = self.due()
        with patch.object(self.service, "_finish", side_effect=SystemExit(23)), self.assertRaises(SystemExit):
            self.service.process_next()
        html = self.output.read_bytes()
        published = read_marker(self.output).published_at
        (self.backups / str(DAY) / "index.html").write_text("fixture damaged page", encoding="utf-8")
        self.assertTrue(self.open().process_next())
        run = self.run_for(key)
        self.assertEqual((run.status, run.attempts[0].backup_status, run.retry_kind), ("published", "failed", "backup"))
        self.assertFalse(run.snapshot_exists)
        self.assertEqual(run.edition_published_at_utc, published)
        self.assertEqual(self.output.read_bytes(), html)
        self.collect.assert_called_once()
        self.analyze.assert_called_once()

    def test_backup_retry_does_not_produce_or_replace_publication(self):
        key = self.due()
        with patch("ai_signal.publish.backup_published", side_effect=OSError("fixture backup")):
            self.assertTrue(self.service.process_next())
        run = self.run_for(key)
        self.assertEqual((run.status, run.retry_kind, run.attempts[0].backup_status), ("published", "backup", "failed"))
        original = self.output.read_bytes()
        marker = read_marker(self.output)
        self.assertEqual(self.service.submit_retry(key, 1, action="retry"), 2)
        self.assertEqual(self.service.submit_retry(key, 1, action="retry"), 2)
        self.assertTrue(self.open().process_next())
        self.assertEqual(self.run_for(key).attempts[1].backup_status, "complete")
        self.assertEqual(verify_snapshot(self.backups / str(DAY)), marker)
        self.assertEqual(self.output.read_bytes(), original)
        self.collect.assert_called_once()
        self.analyze.assert_called_once()

    def test_snapshot_keeps_accepted_retry_on_hold_and_older_retry_cannot_replace_newer_page(self):
        publish(EARLIER, self.db, self.output)
        key = self.due()
        with patch("ai_signal.production.collect", side_effect=OSError("fixture collection failure")):
            self.service.process_next()
        self.service.submit_retry(key, 1, action="retry")
        with self.workflow._write_database() as db:
            snapshot = backup_published(db, self.output, self.db.parent / "fixture-snapshot", read_marker(self.output))
        restored = self.db.parent / "restored"
        (restored / "public").mkdir(parents=True)
        restore_db, restore_page = restored / "live.sqlite3", restored / "public" / "index.html"
        copyfile(snapshot / "ai_signal.sqlite3", restore_db)
        copyfile(snapshot / "index.html", restore_page)
        copy = self.open(restore_db, restore_page)
        self.assertTrue(copy.get_run(key).restore_hold)
        old = restore_page.read_bytes()
        self.assertFalse(copy.process_next())
        self.assertEqual(restore_page.read_bytes(), old)
        self.assertFalse((restored / "backups").exists())
        self.assertFalse(copy.get_schedule().enabled)
        action_id = copy.get_run(key).restore_action_id
        self.assertEqual(copy.submit_retry(key, 2, action="restore", action_id=action_id), 2)
        self.assertTrue(copy.process_next())
        self.assertEqual(copy.get_run(key).status, "published")
        self.assertEqual(copy.submit_retry(key, 2, action="restore", action_id=action_id), 2)
        self.assertEqual(len(copy.get_run(key).attempts), 2)

        publish(LATER, self.db, self.output)
        latest = self.output.read_bytes()
        self.collect.reset_mock()
        self.analyze.reset_mock()
        self.assertTrue(self.service.process_next())
        self.assertEqual(self.run_for(key).attempts[-1].reason, "newer_published")
        self.assertEqual(self.output.read_bytes(), latest)
        self.collect.assert_not_called()
        self.analyze.assert_not_called()
        with self.assertRaises(ActionConflict):
            self.service.submit_retry(key, 0, action="retry")

    def test_snapshot_confirmation_for_phase_one_claim_is_idempotent_from_version_zero(self):
        publish(EARLIER, self.db, self.output)
        key = self.due()
        with self.service.claim(key) as claim:
            self.assertTrue(claim.newly_claimed)
        with patch("ai_signal.storage.register_scheduled_restores"), self.workflow._write_database() as db:
            snapshot = backup_published(db, self.output, self.db.parent / "phase-one-snapshot", read_marker(self.output))
        root = self.db.parent / "phase-one-restore"
        (root / "public").mkdir(parents=True)
        restore_db, restore_page = root / "live.sqlite3", root / "public" / "index.html"
        copyfile(snapshot / "ai_signal.sqlite3", restore_db)
        copyfile(snapshot / "index.html", restore_page)
        copy = self.open(restore_db, restore_page)
        before = copy.get_run(key)
        self.assertEqual((before.version, before.restore_hold, before.retry_kind), (0, True, "production"))
        self.assertIsNotNone(before.restore_action_id)
        self.assertEqual(self.open(restore_db, restore_page).get_run(key).restore_action_id, before.restore_action_id)
        confirmation = {"action": "restore", "action_id": before.restore_action_id}
        self.assertEqual(copy.submit_retry(key, 0, **confirmation), 1)
        self.assertEqual(self.open(restore_db, restore_page).submit_retry(key, 0, **confirmation), 1)
        attempt, = copy.get_run(key).attempts
        self.assertEqual((attempt.status, attempt.retry_of_version), ("queued", 0))
        self.assertTrue(copy.process_next())
        self.assertEqual(copy.submit_retry(key, 0, **confirmation), 1)
        self.assertEqual(len(copy.get_run(key).attempts), 1)
        self.assertEqual(copy.get_run(key).status, "published")
        self.assertEqual(self.analyze.call_count, 2)

    def test_restore_confirmation_replay_does_not_retry_failed_attempt(self):
        publish(EARLIER, self.db, self.output)
        self.analyze.reset_mock()
        key = self.due()
        self.analyze.side_effect = OSError("fixture first analysis failure")
        self.assertTrue(self.service.process_next())
        self.assertEqual(self.service.submit_retry(key, 1, action="retry"), 2)
        copied = self.restore_copy("restore-running-retry")
        restored = copied.get_run(key)
        self.assertEqual((restored.version, restored.status, restored.restore_hold), (2, "queued", True))
        confirmation = {"action": "restore", "action_id": restored.restore_action_id}
        with self.assertRaises(ActionConflict):
            copied.submit_retry(key, 2, action="retry")
        with self.assertRaises(ActionConflict):
            copied.submit_retry(key, 1, **confirmation)
        self.assertEqual(copied.submit_retry(key, 2, **confirmation), 2)
        self.assertEqual(copied.submit_retry(key, 2, **confirmation), 2)
        self.assertEqual(len(copied.get_run(key).attempts), 2)
        self.assertEqual(self.analyze.call_count, 1)

        def fail_restored_analysis(*args, **kwargs):
            self.assertEqual(copied.get_run(key).status, "running")
            self.assertEqual(copied.submit_retry(key, 2, **confirmation), 2)
            self.assertEqual(len(copied.get_run(key).attempts), 2)
            raise OSError("fixture restored analysis failure")

        self.analyze.side_effect = fail_restored_analysis
        self.assertTrue(copied.process_next())
        self.assertEqual(copied.get_run(key).status, "failed")
        self.assertEqual(copied.submit_retry(key, 2, **confirmation), 2)
        restarted = self.open(copied.workflow.db_path, copied.workflow.output)
        self.assertEqual(restarted.submit_retry(key, 2, **confirmation), 2)
        self.assertFalse(restarted.process_next())
        self.assertEqual(len(restarted.get_run(key).attempts), 2)
        self.assertEqual(self.analyze.call_count, 2)
        self.assertEqual(self.output.read_bytes(), copied.workflow.output.read_bytes())

        self.assertEqual(restarted.submit_retry(key, 2, action="retry"), 3)
        self.assertEqual(restarted.submit_retry(key, 2, **confirmation), 2)
        self.analyze.side_effect = make_draft
        self.assertTrue(restarted.process_next())
        self.assertEqual(restarted.get_run(key).status, "published")
        self.assertEqual(len(restarted.get_run(key).attempts), 3)
        self.assertEqual(self.analyze.call_count, 3)

    def test_replayed_confirmation_cannot_release_a_new_snapshot_hold(self):
        publish(EARLIER, self.db, self.output)
        key = self.due()
        with patch.object(self.analyze, "side_effect", OSError("fixture analysis failure")):
            self.assertTrue(self.service.process_next())
        self.service.submit_retry(key, 1, action="retry")
        first = self.restore_copy("first-restore")
        first_id = first.get_run(key).restore_action_id
        self.assertEqual(first.submit_retry(key, 2, action="restore", action_id=first_id), 2)
        second = self.restore_copy("second-restore", source=first)
        second_id = second.get_run(key).restore_action_id
        self.assertNotEqual(first_id, second_id)
        self.assertEqual(second.submit_retry(key, 2, action="restore", action_id=first_id), 2)
        self.assertTrue(second.get_run(key).restore_hold)
        self.assertFalse(second.process_next())
        self.assertEqual(len(second.get_run(key).attempts), 2)
        self.assertEqual(self.analyze.call_count, 2)
        self.assertEqual(second.submit_retry(key, 2, action="restore", action_id=second_id), 2)
        self.assertFalse(second.get_run(key).restore_hold)
