import io
import json
import os
import sqlite3
import subprocess
import sys
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager, nullcontext, redirect_stderr, redirect_stdout
from dataclasses import asdict, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from shutil import copyfile, copytree
from tempfile import TemporaryDirectory
from threading import Event
from time import monotonic, sleep
from unittest.mock import patch

import httpx

from ai_signal.__main__ import publish_main
from ai_signal.analysis import analyze
from ai_signal.brief import Window, utc_text
from ai_signal.deepseek import DeepSeekError, DeepSeekErrorCode
from ai_signal.draft_workflow import DraftWorkflow, file_sha
from ai_signal.file_output import write_text_atomically
from ai_signal.publication_files import PublicationBusy, backup_published, publication_lock, read_marker, verify_snapshot
from ai_signal.publish import publish, run_publication
from ai_signal.render import page_item
from ai_signal.storage import read_edition, save_edition
from ai_signal.task_records import TaskRecords
from ai_signal.workbench_views import latest_closed
from test_analysis import KEY, USAGE, completion, fixture, fixture_settings
from test_draft_workflow import make_draft_with_usage
from test_publish import EARLIER, LATEST, make_candidates, make_draft, page_payload

try:
    from ai_signal.workbench import create_app
except ModuleNotFoundError as error:
    if error.name != "flask":
        raise
    create_app = None


@unittest.skipUnless(create_app, "需要安装 workbench 可选依赖")
class WorkbenchTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.workflow = DraftWorkflow(self.root / "brief.sqlite3", self.root / "public" / "index.html")
        self.open_app()
        fixture_settings(self.workflow.db_path)
        self.collect = self.start_patch("ai_signal.production.collect", side_effect=make_candidates)
        self.analyze = self.start_patch("ai_signal.production.analyze", side_effect=make_draft_with_usage)

    def open_app(self):
        self.app = create_app(self.workflow)
        self.app.testing = True
        self.client = self.app.test_client()
        self.assertEqual(self.client.get("/").status_code, 200)

    def start_patch(self, target, **options):
        replacement = patch(target, **options)
        self.addCleanup(replacement.stop)
        return replacement.start()

    def issue_url(self, suffix="", *, day=LATEST):
        return f"/issues/{day}{suffix}"

    def get_status(self, client=None, *, day=LATEST):
        return (client or self.client).get(self.issue_url("/status", day=day)).json

    def post(self, url="/issues", *, client=None, **fields):
        client = client or self.client
        with client.session_transaction() as session:
            token = session["csrf"]
        return client.post(url, data={"csrf": token, **fields})

    def enqueue(self, *, day=LATEST):
        response = self.post(date=str(day))
        self.assertEqual((response.status_code, response.location), (303, self.issue_url(day=day)))

    def preview(self, version=1):
        return self.client.get(self.issue_url(f"/preview?version={version}"))

    def publish_previous_edition(self):
        with redirect_stdout(io.StringIO()), patch("ai_signal.publish.run_publication", side_effect=self.legacy_run):
            publish(EARLIER, self.workflow.db_path, self.workflow.output)
        self.collect.reset_mock()
        self.analyze.reset_mock()

    def invoke_publish(self):
        stdout, stderr = io.StringIO(), io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            code = publish_main([
                "--date", str(LATEST), "--db", str(self.workflow.db_path), "--output", str(self.workflow.output),
            ])
        return code, stdout.getvalue(), stderr.getvalue()

    @staticmethod
    def legacy_run(*args, **options):
        return run_publication(*args, **{**options, "automatic": False})

    def interrupt_publication(self):
        with (patch("ai_signal.publish.mark_published", side_effect=sqlite3.OperationalError("模拟写库中断")),
              patch("ai_signal.publish.run_publication", side_effect=self.legacy_run)):
            code, _, error = self.invoke_publish()
        self.assertEqual(code, 1)
        self.assertIn("mark_published", error)
        marker = read_marker(self.workflow.output)
        self.assertEqual(marker.edition_date, str(LATEST))
        with self.workflow.read_database() as db:
            row = db.execute("SELECT published_at_utc FROM editions WHERE edition_date = ?", (str(LATEST),)).fetchone()
            self.assertIsNone(row[0])
        self.collect.reset_mock()
        self.analyze.reset_mock()
        return marker

    def wait_status(self, state):
        deadline = monotonic() + 10
        while monotonic() < deadline:
            issue = self.get_status()
            if issue and issue["status"] == state:
                return issue
            sleep(.03)
        self.fail(f"未进入 {state}，当前为 {self.get_status()}")

    def test_empty_and_published_history_read_only_and_cutoff(self):
        self.assertIn("暂无期次记录", self.client.get("/").text)
        self.assertEqual(latest_closed(datetime(2026, 11, 20, tzinfo=UTC)), LATEST)
        self.assertEqual(latest_closed(datetime(2026, 11, 20, tzinfo=UTC) - timedelta(seconds=1)), EARLIER)
        self.assertEqual(self.post(date="2026-02-30").status_code, 400)
        self.assertEqual(self.post(date="9999-06-01").status_code, 400)
        self.publish_previous_edition()
        since = read_marker(self.workflow.output).published_at
        edition = self.client.get(self.issue_url(day=EARLIER))
        self.assertIn("暂无记录", edition.text)
        self.assertIn(f'datetime="{since}"', edition.text)
        self.assertIn('id="view-published"', edition.text)
        self.assertEqual(self.get_status(day=EARLIER)["status"], "published")
        self.enqueue(day=EARLIER)
        self.assertIsNone(self.workflow.get_task(EARLIER))
        self.assertEqual(self.post(date=str(EARLIER - timedelta(days=1))).status_code, 409)
        self.collect.assert_not_called()

    def test_issue_views_expose_jump_targets_and_keep_zero_token_usage(self):
        self.publish_previous_edition()
        published = self.client.get(self.issue_url(day=EARLIER)).text
        self.assertEqual(published.count("查看简报"), 1)
        self.assertIn(f'href="{self.issue_url("/published", day=EARLIER)}"', published)
        self.assertNotIn("data-reading", published)
        self.assertIn("已发布简报", self.client.get(self.issue_url("/published", day=EARLIER)).text)
        listing = self.client.get("/").text
        self.assertIn('id="create-title" tabindex="-1" autofocus>新建制作期次', listing)
        self.assertIn("发布于", listing)
        self.assertEqual(listing.count(f'data-date="{EARLIER}" data-bucket="published"'), 1)

        def draft_with_zero_usage(candidates, output, *, model=None, settings=None):
            make_draft_with_usage(candidates, output)
            data = json.loads(output.read_bytes())
            data["usage"]["total_tokens"] = 0
            write_text_atomically(output, json.dumps(data))

        self.analyze.side_effect = draft_with_zero_usage
        self.enqueue()
        self.assertTrue(self.workflow.process_next())
        detail = self.client.get(self.issue_url()).text
        self.assertIn(f'data-view-edition="{LATEST}"', detail)
        self.assertIn('id="issue-heading" class="page-head" tabindex="-1"', detail)
        self.assertIn('href="#statistics-heading">制作数据</a>', detail)
        self.assertIn('id="statistics-heading" tabindex="-1"', detail)
        self.assertIn('id="attempt-toggle-analyze" data-scroll-anchor', detail)
        for stage in ("collect", "analyze", "validate"):
            self.assertIn(f'aria-labelledby="attempt-action-{stage} stage-label-{stage}"', detail)
        self.assertIn("总 Token 0", detail.split('id="attempt-analyze-1"', 1)[1])
        self.assertIn("<dt>总 Token</dt><dd>0</dd>", detail.split("最近一次整理 · 第 1 次", 1)[1])
        preview = self.preview().text
        for section in ("github", "politics", "technology"):
            self.assertIn(f'href="#{section}"', preview)
            self.assertIn(f'id="{section}" tabindex="-1"', preview)
        self.assertIn('aria-controls="confirm-publication"', preview)

    def test_workspace_filters_search_and_published_reader_use_read_only_records(self):
        self.publish_previous_edition()
        self.enqueue()
        self.assertTrue(self.workflow.process_next())
        marker = read_marker(self.workflow.output)
        database, page = self.workflow.db_path.read_bytes(), self.workflow.output.read_bytes()
        before = (self.collect.call_count, self.analyze.call_count)

        for key, day, title in (("ready", LATEST, "待审草稿"), ("published", EARLIER, "已发布期次")):
            response = self.client.get("/issues", query_string={"status": key, "q": str(day)})
            self.assertEqual(response.status_code, 200)
            html = response.text
            self.assertIn(f"<h1>{title}</h1>", html)
            self.assertIn(f'data-date="{day}" data-bucket="{key}"', html)
            self.assertIn('class="empty-state" role="status" hidden', html)
            self.assertIn('id="create-issue"', html)

        no_match = self.client.get("/issues", query_string={"status": "published", "q": str(LATEST)}).text
        self.assertIn('class="list-card card" hidden', no_match)
        self.assertIn('class="empty-state" role="status"><strong>没有匹配的期次', no_match)

        reader = self.client.get(self.issue_url("/published", day=EARLIER))
        self.assertEqual(reader.status_code, 200)
        self.assertIn(f'datetime="{marker.published_at}"', reader.text)
        self.assertIn('aria-label="已发布栏目"', reader.text)
        self.assertNotIn("确认发布", reader.text)
        self.assertEqual(self.client.get(self.issue_url("/published")).status_code, 404)
        self.assertEqual((self.collect.call_count, self.analyze.call_count), before)
        self.assertEqual((self.workflow.db_path.read_bytes(), self.workflow.output.read_bytes()), (database, page))

    def test_automatic_progress_and_legacy_published_history(self):
        self.publish_previous_edition()
        analyzing, release = Event(), Event()

        def hold_analysis(*_, **_options):
            analyzing.set()
            if not release.wait(10):
                raise TimeoutError("等待测试整理超时")
            raise ValueError("模拟自动整理失败")

        self.analyze.side_effect = hold_analysis
        with ThreadPoolExecutor(max_workers=1) as pool:
            run = pool.submit(self.invoke_publish)
            try:
                self.assertTrue(analyzing.wait(5))
                issue = self.get_status()
                self.assertEqual((issue["status"], issue["stage"]), ("running", "analyze"))
                self.assertEqual([(a["stage"], a["status"]) for a in issue["attempts"]],
                                 [("collect", "success"), ("analyze", "running")])
                self.assertIsNotNone(issue["latest"]["analyze"]["started"])
                self.assertIsNone(issue["latest"]["analyze"]["finished"])
                overview = self.client.get("/").text
                self.assertRegex(overview, r'(?s)step active".*?AI 整理</p>\s*<p class="step-time">进行中')
                detail = self.client.get(self.issue_url()).text
                self.assertRegex(detail, r'(?s)id="stage-analyze"[^>]*data-kind="active".*?status-running">进行中')
                self.assertIn('data-start=', detail)
                self.assertIn('最近尝试 ·', detail)
            finally:
                release.set()
            code, _, stderr = run.result(timeout=10)
        self.assertEqual(code, 1, stderr)
        for status, label in (("failed", "失败"), ("interrupted", "中断")):
            if status == "interrupted":
                with closing(sqlite3.connect(self.workflow.db_path)) as db, db:
                    db.execute("UPDATE production_attempts SET status = 'interrupted' "
                               "WHERE edition_date = ? AND stage = 'analyze'", (str(LATEST),))
                    TaskRecords(db, str(LATEST)).update_automatic(status, stage="analyze")
            detail = self.client.get(self.issue_url()).text
            self.assertRegex(detail, rf'(?s)id="stage-analyze"[^>]*data-kind="failed".*?status-{status}">{label}')
        published = self.client.get(self.issue_url(day=EARLIER)).text
        self.assertIn("暂无阶段记录", published)
        self.assertIn(f'datetime="{read_marker(self.workflow.output).published_at}"', published)
        self.assertNotIn('data-kind="done"', published)

    def test_long_model_is_retained_in_diagnostics_and_search_links_return_to_all(self):
        model = "deepseek-" + "x" * 87

        with patch.dict(os.environ, {"DEEPSEEK_MODEL": model}):
            self.enqueue()
        self.assertTrue(self.workflow.process_next())
        self.assertEqual(self.get_status()["latest"]["analyze"]["summary"]["model"], model)
        listing = self.client.get("/issues", query_string={"status": "ready", "q": str(LATEST)}).text
        self.assertIn(f'href="{self.issue_url()}?status=ready&amp;q={LATEST}"', listing)
        self.assertIn(f'href="/issues?status=published&amp;q={LATEST}"', listing)
        detail = self.client.get(self.issue_url(), query_string={"q": f"  {LATEST} extra"}).text
        self.assertRegex(detail, rf'id="back-to-issues"[^>]*href="/issues\?q={LATEST}"')
        self.assertIn(f'<dt>模型</dt><dd>{model}</dd>', detail)
        self.assertRegex(self.client.get(self.issue_url()).text, r'id="back-to-issues"[^>]*href="/issues"')

    def test_navigation_counts_match_list_and_read_only_required_rows(self):
        self.publish_previous_edition()
        self.prepare_approval()
        self.assertEqual(self.confirm_publication().status_code, 303)
        running, failed, held = (str(EARLIER - timedelta(days=offset)) for offset in (1, 2, 3))
        with closing(sqlite3.connect(self.workflow.db_path)) as db, db:
            for day, status in ((running, "running"), (failed, "failed")):
                records = TaskRecords(db, day)
                records.create("automatic")
                records.update_automatic(status, stage="analyze")
            TaskRecords(db, held).create("manual")
            db.execute("UPDATE production_tasks SET restore_hold = 1 WHERE edition_date = ?", (held,))

        database = self.workflow.read_database
        statements = []

        @contextmanager
        def traced_read():
            with database() as db:
                db.set_trace_callback(statements.append)
                yield db

        with patch.object(self.workflow, "read_database", traced_read):
            for path in (self.issue_url(day=EARLIER), self.issue_url("/preview?version=1"),
                         self.issue_url("/preview?version=9")):
                statements.clear()
                html = self.client.get(path).text
                self.assertIn('<b class="nav-count">5</b>', html)
                self.assertTrue(any("COUNT(*) AS total" in sql and "GROUP BY published" in sql for sql in statements))
                self.assertFalse(any("SELECT days.edition_date," in sql for sql in statements))
                self.assertFalse(any("FROM items" in sql for sql in statements))

            statements.clear()
            overview = self.client.get("/").text
            self.assertEqual(overview.count('class="edition-grid edition-row"'), 4)
            self.assertTrue(any("ORDER BY days.edition_date DESC LIMIT 4" in sql for sql in statements))
            self.assertNotIn(f'data-date="{held}"', overview)
            self.assertIn('data-dates-url="/issues/calendar"', overview)
            dates = self.client.get("/issues/calendar").json
            self.assertEqual([row[0] for row in dates["dates"]], [str(LATEST), str(EARLIER), running, failed, held])
            self.assertEqual(dates["latest"], str(EARLIER))

        listing = self.client.get("/issues?status=running").text
        for day, bucket in ((LATEST, "running"), (running, "running"), (EARLIER, "published"), (failed, "failed")):
            self.assertIn(f'data-date="{day}" data-bucket="{bucket}"', listing)
        self.assertRegex(listing, r'data-filter="running"[^>]+aria-current="true">\s*[^\n]+filter-count mono">2</span>')
        with closing(sqlite3.connect(self.workflow.db_path)) as db, db:
            db.execute("UPDATE publication_approvals SET restore_hold = 1 WHERE edition_date = ?", (str(LATEST),))
        self.assertEqual(self.get_status()["status"], "restored_publish")
        listing = self.client.get("/issues?status=ready").text
        self.assertIn(f'data-date="{LATEST}" data-bucket="ready"', listing)
        self.assertRegex(listing, r'data-filter="ready"[^>]+aria-current="true">\s*[^\n]+filter-count mono">1</span>')

    def test_homepage_marker_is_displayed_read_only_until_cli_recovers_publication(self):
        self.publish_previous_edition()
        marker = self.interrupt_publication()
        page = self.workflow.output.read_bytes()
        database = self.workflow.db_path.read_bytes()
        backup = self.root / "backups" / str(LATEST)
        self.assertFalse(backup.exists())

        listing = self.client.get("/")
        self.assertEqual(listing.status_code, 200)
        self.assertEqual(listing.text.count(f'datetime="{marker.edition_date}"'), 1)
        self.assertIn(f'datetime="{marker.published_at}"', listing.text)
        self.assertIn("已发布", listing.text)
        detail = self.client.get(self.issue_url())
        self.assertEqual(detail.status_code, 200)
        self.assertIn(f'datetime="{marker.published_at}"', detail.text)
        self.assertIn('id="view-published"', detail.text)
        self.assertNotIn("开始制作", detail.text)
        status = self.get_status()
        self.assertEqual((status["date"], status["status"], status["published_at"]),
                         (marker.edition_date, "published", marker.published_at))
        self.assertEqual(self.workflow.db_path.read_bytes(), database)

        self.enqueue()
        self.assertEqual(self.post(self.issue_url("/retry"), attempts=0).status_code, 409)
        self.assertEqual(self.post(self.issue_url("/regenerate"), version=1).status_code, 409)
        self.assertIsNone(self.workflow.get_task(LATEST))
        self.assertFalse(self.workflow.process_next())
        self.assertEqual(self.workflow.db_path.read_bytes(), database)
        self.assertFalse(backup.exists())

        code, stdout, stderr = self.invoke_publish()
        self.assertEqual(code, 0, stderr)
        self.assertIn(f"依首页标记恢复 {LATEST} 期发布时间 {marker.published_at}", stdout)
        self.assertEqual(self.workflow.output.read_bytes(), page)
        self.assertEqual((backup / "index.html").read_bytes(), page)
        self.assertEqual(verify_snapshot(backup), marker)
        with self.workflow.read_database() as db:
            row = db.execute("SELECT published_at_utc FROM editions WHERE edition_date = ?", (str(LATEST),)).fetchone()
            self.assertEqual(row[0], marker.published_at)
        self.collect.assert_not_called()
        self.analyze.assert_not_called()

    def test_worker_drops_an_action_queued_before_cli_switched_the_homepage(self):
        self.enqueue()
        marker = self.interrupt_publication()
        self.assertEqual(self.workflow.get_task(LATEST)["pending_action"], "start")
        status = self.get_status()
        self.assertEqual((status["status"], status["published_at"], status["pending"]),
                         ("published", marker.published_at, None))

        self.assertTrue(self.workflow.process_next())
        self.assertFalse(self.workflow.process_next())
        self.assertIsNone(self.workflow.get_task(LATEST)["pending_action"])
        after = self.get_status()
        self.assertEqual((after["status"], after["published_at"], after["pending"], after["attempts"]),
                         ("published", marker.published_at, None, []))
        with self.workflow.read_database() as db:
            row = db.execute("SELECT published_at_utc FROM editions WHERE edition_date = ?", (str(LATEST),)).fetchone()
            self.assertIsNone(row[0])
        self.collect.assert_not_called()
        self.analyze.assert_not_called()

    def prepare_approval(self, *, day=LATEST):
        self.enqueue(day=day)
        self.assertTrue(self.workflow.process_next())
        draft = self.workflow.read_draft(day, 1)
        self.collect.reset_mock()
        self.analyze.reset_mock()
        return draft

    def confirm_publication(self, *, version=1, day=LATEST, client=None):
        return self.post(self.issue_url("/publish", day=day), version=version, client=client)

    def test_approved_version_matches_database_page_and_backup_and_publishes_once(self):
        self.publish_previous_edition()
        previous = self.workflow.output.read_bytes()
        draft = self.prepare_approval()
        preview = self.preview()
        self.assertIn("确认发布", preview.text)
        self.assertIn(f"确认发布 {LATEST} 期 v1", preview.text)
        self.assertEqual(self.client.post(self.issue_url("/publish"), data={"version": 1}).status_code, 403)
        second_tab = self.app.test_client()
        second_tab.get("/")
        self.assertEqual(self.confirm_publication().status_code, 303)
        self.assertEqual(self.confirm_publication(client=second_tab).status_code, 303)
        self.assertEqual(self.get_status()["status"], "waiting_publish")
        self.assertEqual(self.post(self.issue_url("/regenerate"), version=1).status_code, 409)
        self.assertEqual(self.workflow.output.read_bytes(), previous)
        with patch("ai_signal.publish.write_text_atomically", wraps=write_text_atomically) as swap:
            self.assertTrue(self.workflow.process_next())
            marker = read_marker(self.workflow.output)
            self.assertEqual(self.confirm_publication().status_code, 303)
            self.assertFalse(self.workflow.process_next())
            swap.assert_called_once()

        self.assertEqual(read_marker(self.workflow.output), marker)
        self.assertEqual(self.get_status()["published_at"], marker.published_at)
        self.assertIn("备份 已完成", self.client.get(self.issue_url()).text)
        archived_draft = self.preview()
        self.assertEqual(archived_draft.status_code, 200)
        self.assertIn("草稿存档", archived_draft.text)
        self.assertIn('aria-label="草稿栏目"', archived_draft.text)
        self.assertNotIn("确认发布", archived_draft.text)
        self.assertNotIn("原发布时间", archived_draft.text)
        expected = sorted(draft.items, key=lambda item: item.section)
        payload = page_payload(self.workflow.output)
        self.assertEqual(payload["items"], [page_item(asdict(item)) for item in expected])
        self.assertEqual([entry["date"] for entry in payload["history"]], [str(EARLIER)])
        backup = self.root / "backups" / str(LATEST)
        self.assertEqual(verify_snapshot(backup), marker)
        self.assertEqual((backup / "index.html").read_bytes(), self.workflow.output.read_bytes())
        with self.workflow.read_database() as db:
            edition, items = read_edition(db, str(LATEST))
            window = Window.for_date(LATEST)
            self.assertEqual((edition["window_start_utc"], edition["window_end_utc"]),
                             (utc_text(window.start), utc_text(window.end)))
            self.assertEqual([dict(source)["url"] for row in items for source in row["sources"]],
                             [source.url for item in expected for source in item.sources])
            self.assertEqual(db.execute("SELECT COUNT(*) FROM publication_approvals").fetchone()[0], 1)
        self.collect.assert_not_called()
        self.analyze.assert_not_called()

    def test_publish_rejects_stale_versions_and_artifacts_changed_after_confirmation(self):
        self.publish_previous_edition()
        old = self.workflow.output.read_bytes()
        self.prepare_approval()
        self.assertEqual(self.post(self.issue_url("/regenerate"), version=1).status_code, 303)
        self.assertTrue(self.workflow.process_next())
        self.assertEqual(self.confirm_publication(version=1).status_code, 409)
        draft = self.workflow.read_draft(LATEST, 2)
        self.assertEqual(self.confirm_publication(version=2).status_code, 303)
        draft.analysis_path.write_bytes(draft.analysis_path.read_bytes() + b" ")
        self.collect.reset_mock()
        self.analyze.reset_mock()
        self.assertTrue(self.workflow.process_next())
        status = self.get_status()
        self.assertEqual((status["status"], status["publication"]["error"]), ("publish_failed", "approval_invalid"))
        self.assertIn("获批草稿已失效", self.client.get(self.issue_url()).text)
        self.assertEqual(self.post(self.issue_url("/retry"), version=2).status_code, 409)
        self.assertEqual(self.workflow.output.read_bytes(), old)
        with self.workflow.read_database() as db:
            self.assertEqual(db.execute("SELECT edition_date FROM editions").fetchone()[0], str(EARLIER))
            self.assertEqual(db.execute("SELECT COUNT(*) FROM editions").fetchone()[0], 1)
        self.collect.assert_not_called()
        self.analyze.assert_not_called()

    def test_queued_old_draft_cannot_overwrite_newer_formal_homepage(self):
        self.prepare_approval(day=EARLIER)
        self.assertEqual(self.confirm_publication(day=EARLIER).status_code, 303)
        code, _, error = self.invoke_publish()
        self.assertEqual(code, 0, error)
        page = self.workflow.output.read_bytes()
        self.collect.reset_mock()
        self.analyze.reset_mock()
        self.assertEqual(self.confirm_publication(day=EARLIER).status_code, 409)
        self.assertTrue(self.workflow.process_next())
        self.assertEqual(self.get_status(day=EARLIER)["publication"]["error"], "edition_unavailable")
        old_preview = self.client.get(self.issue_url("/preview?version=1", day=EARLIER))
        self.assertEqual(old_preview.status_code, 200)
        self.assertNotIn("确认发布", old_preview.text)
        self.assertEqual(self.workflow.output.read_bytes(), page)
        self.collect.assert_not_called()
        self.analyze.assert_not_called()

    def test_matching_prepared_edition_is_reused_and_conflicting_edition_is_preserved(self):
        self.publish_previous_edition()
        draft = self.prepare_approval()
        prior = self.workflow.output.read_bytes()
        with closing(sqlite3.connect(self.workflow.db_path)) as db:
            prepared = [replace(draft.items[0], title="CLI 准备稿内容"), *draft.items[1:]]
            save_edition(db, str(LATEST), Window.for_date(LATEST), prepared, section_status=draft.section_status)
            original = db.execute("SELECT id, title FROM items WHERE edition_date = ?", (str(LATEST),)).fetchall()
        self.assertEqual(self.confirm_publication().status_code, 303)
        self.assertTrue(self.workflow.process_next())
        self.assertEqual(self.get_status()["publication"]["error"], "prepared_conflict")
        self.assertEqual(self.workflow.output.read_bytes(), prior)
        self.assertEqual(self.workflow.read_draft(LATEST, 1), draft)
        with closing(sqlite3.connect(self.workflow.db_path)) as db, db:
            self.assertEqual(db.execute("SELECT id, title FROM items WHERE edition_date = ?", (str(LATEST),)).fetchall(),
                             original)
            db.execute("UPDATE items SET title = ? WHERE id = ?", (draft.items[0].title, original[0][0]))
            prepared_at = db.execute("SELECT prepared_at_utc FROM editions WHERE edition_date = ?",
                                     (str(LATEST),)).fetchone()[0]
        self.assertEqual(self.post(self.issue_url("/retry"), version=1).status_code, 303)
        self.assertTrue(self.workflow.process_next())
        self.assertEqual(self.get_status()["status"], "published")
        with self.workflow.read_database() as db:
            edition, items = read_edition(db, str(LATEST))
            self.assertEqual(edition["prepared_at_utc"], prepared_at)
            self.assertEqual({row["id"] for row in items}, {row[0] for row in original})
        self.collect.assert_not_called()
        self.analyze.assert_not_called()

    def test_failed_page_replacement_preserves_previous_publication_and_reuses_approval(self):
        self.publish_previous_edition()
        original = self.workflow.output.read_bytes()
        old_marker = read_marker(self.workflow.output)
        self.prepare_approval()
        self.assertEqual(self.confirm_publication().status_code, 303)
        approval_time = self.get_status()["publication"]["approved_at_utc"]
        with patch("ai_signal.publish.write_text_atomically", side_effect=OSError("模拟无法替换首页")):
            self.assertTrue(self.workflow.process_next())
        self.assertEqual(self.get_status()["publication"]["failure_stage"], "replace")
        self.assertIn("发布失败", self.client.get(self.issue_url()).text)
        self.assertEqual(self.workflow.output.read_bytes(), original)
        self.assertEqual(self.get_status(day=EARLIER)["published_at"], old_marker.published_at)
        self.assertEqual(self.post(self.issue_url("/retry"), version=1).status_code, 303)
        self.assertTrue(self.workflow.process_next())
        self.assertEqual(self.get_status()["status"], "published")
        self.assertEqual(self.get_status()["publication"]["approved_at_utc"], approval_time)
        self.collect.assert_not_called()
        self.analyze.assert_not_called()

    def test_workbench_restarts_after_swap_and_repairs_original_publication_time(self):
        self.publish_previous_edition()
        self.prepare_approval()
        self.assertEqual(self.confirm_publication().status_code, 303)
        with patch("ai_signal.publish.mark_published", side_effect=sqlite3.OperationalError("模拟中断")):
            self.assertFalse(self.workflow.process_next())
        page = self.workflow.output.read_bytes()
        marker = read_marker(self.workflow.output)
        status = self.get_status()
        self.assertEqual((status["status"], status["published_at"], status["publication"]["backup_status"]),
                         ("published", marker.published_at, "queued"))
        with self.workflow.read_database() as db:
            self.assertIsNone(db.execute("SELECT published_at_utc FROM editions WHERE edition_date = ?",
                                         (str(LATEST),)).fetchone()[0])
        self.open_app()
        with patch("ai_signal.publish.write_text_atomically", side_effect=AssertionError("不应再次换页")):
            self.assertTrue(self.workflow.process_next())
        self.assertEqual(self.get_status()["publication"]["backup_status"], "complete")
        self.assertEqual(self.workflow.output.read_bytes(), page)
        self.assertEqual(verify_snapshot(self.root / "backups" / str(LATEST)), marker)
        self.collect.assert_not_called()
        self.analyze.assert_not_called()

    def test_backup_failure_retry_uses_published_page_even_if_draft_is_missing(self):
        self.publish_previous_edition()
        draft = self.prepare_approval()
        self.assertEqual(self.confirm_publication().status_code, 303)
        from ai_signal.publication_files import backup_published

        def fail_current(db, output, root, marker):
            if marker.edition_date == str(LATEST):
                raise OSError("模拟本期备份失败")
            return backup_published(db, output, root, marker)

        with patch("ai_signal.publish.backup_published", side_effect=fail_current):
            self.assertTrue(self.workflow.process_next())
        status = self.get_status()
        self.assertEqual((status["status"], status["publication"]["backup_status"]), ("published", "failed"))
        self.assertIn("已发布，备份待补", self.client.get(self.issue_url()).text)
        draft.analysis_path.unlink()
        page = self.workflow.output.read_bytes()
        self.assertEqual(self.post(self.issue_url("/retry"), version=1).status_code, 303)
        with patch("ai_signal.publish.render_page", side_effect=AssertionError("不应再次渲染")):
            self.assertTrue(self.workflow.process_next())
        self.assertEqual(self.get_status()["publication"]["backup_status"], "complete")
        self.assertEqual(self.workflow.output.read_bytes(), page)
        self.assertEqual(verify_snapshot(self.root / "backups" / str(LATEST)), read_marker(self.workflow.output))
        self.collect.assert_not_called()
        self.analyze.assert_not_called()

    def test_worker_reconciles_process_exit_after_snapshot_exists(self):
        self.prepare_approval()
        self.assertEqual(self.confirm_publication().status_code, 303)
        script = """
import os
import sys
from pathlib import Path
from unittest.mock import patch
from ai_signal.approvals import ApprovalRecords
from ai_signal.draft_workflow import DraftWorkflow

original = ApprovalRecords.mark_published
def leave_running(self, version, published_at, backup_status, **options):
    if backup_status == "complete":
        os._exit(29)
    return original(self, version, published_at, backup_status, **options)

with patch.object(ApprovalRecords, "mark_published", leave_running), patch(
    "ai_signal.production.collect", side_effect=AssertionError("unexpected collection")
), patch("ai_signal.production.analyze", side_effect=AssertionError("unexpected analysis")):
    DraftWorkflow(Path(sys.argv[1]), Path(sys.argv[2])).process_next()
"""
        exited = subprocess.run([sys.executable, "-c", script, str(self.workflow.db_path), str(self.workflow.output)],
                                capture_output=True, text=True, timeout=20)
        self.assertEqual(exited.returncode, 29, exited.stderr)
        self.assertEqual(self.get_status()["publication"]["backup_status"], "running")
        backup = self.root / "backups" / str(LATEST)
        snapshot = (backup / "ai_signal.sqlite3").read_bytes()
        page = self.workflow.output.read_bytes()
        self.open_app()
        self.assertTrue(self.workflow.process_next())
        self.assertEqual(self.get_status()["publication"]["backup_status"], "complete")
        self.assertEqual((backup / "ai_signal.sqlite3").read_bytes(), snapshot)
        self.assertEqual(self.workflow.output.read_bytes(), page)
        self.collect.assert_not_called()
        self.analyze.assert_not_called()

    def test_restart_after_claim_can_publish_without_a_new_confirmation(self):
        self.prepare_approval()
        self.assertEqual(self.confirm_publication().status_code, 303)
        with patch("ai_signal.draft_workflow.run_publication", side_effect=SystemExit(23)):
            with self.assertRaises(SystemExit):
                self.workflow.process_next()
        self.assertEqual(self.get_status()["status"], "publishing")
        self.assertFalse(self.workflow.output.exists())
        self.open_app()
        self.assertTrue(self.workflow.process_next())
        self.assertEqual(self.get_status()["publication"]["backup_status"], "complete")
        self.collect.assert_not_called()
        self.analyze.assert_not_called()

    def test_snapshot_start_holds_old_actions_but_original_restart_resumes_them(self):
        published_day = EARLIER - timedelta(days=1)
        with redirect_stdout(io.StringIO()):
            publish(published_day, self.workflow.db_path, self.workflow.output)
        marker = read_marker(self.workflow.output)
        page = self.workflow.output.read_bytes()
        self.prepare_approval(day=EARLIER)
        self.assertEqual(self.confirm_publication(day=EARLIER).status_code, 303)
        self.assertEqual(self.post(date=str(LATEST), model="deepseek-v4-pro").status_code, 303)
        self.workflow.set_default_model("deepseek-flash")
        attempts = self.workflow.get_task(EARLIER)["attempts"]
        with self.workflow.read_database() as db:
            snapshot = backup_published(db, self.workflow.output, self.root / "history", marker)
        self.assertEqual(verify_snapshot(snapshot), marker)

        with patch("ai_signal.publish.write_text_atomically", wraps=write_text_atomically) as swap:
            for legacy in (False, True):
                with self.subTest(legacy=legacy):
                    root = self.root / ("legacy-restored" if legacy else "restored")
                    restored = DraftWorkflow(root / self.workflow.db_path.name, root / "public" / "index.html")
                    restored.output.parent.mkdir(parents=True)
                    copyfile(snapshot / "index.html", restored.output)
                    copyfile(snapshot / "ai_signal.sqlite3", restored.db_path)
                    # Even with the exact reviewed artifacts available, copied approval needs confirmation.
                    copytree(self.workflow.artifact_root, restored.artifact_root)
                    if legacy:
                        with closing(sqlite3.connect(restored.db_path)) as db:
                            db.executescript("""
                                ALTER TABLE production_tasks DROP COLUMN restore_hold;
                                ALTER TABLE publication_approvals DROP COLUMN restore_hold;
                            """)
                    app = create_app(restored)
                    checked = Event()
                    process_next = restored.process_next

                    def check_queue():
                        try:
                            return process_next()
                        finally:
                            checked.set()

                    with patch.object(restored, "process_next", side_effect=check_queue), app.extensions["workbench_worker"]:
                        self.assertTrue(checked.wait(5))
                    self.assertFalse(restored.process_next())
                    client = app.test_client()
                    self.assertIn("制作待确认", client.get("/").text)
                    self.assertEqual(self.get_status(client, day=EARLIER)["status"], "restored_publish")
                    self.assertEqual(self.get_status(client)["status"], "restored_production")
                    self.assertEqual(self.get_status(client, day=published_day)["published_at"], marker.published_at)
                    self.assertEqual(restored.get_task(EARLIER)["attempts"], attempts)
                    self.assertEqual(restored.output.read_bytes(), page)
                    self.assertFalse((root / "backups").exists())
                    self.collect.assert_not_called()
                    self.analyze.assert_not_called()
                    swap.assert_not_called()

            self.open_app()
            self.assertTrue(self.workflow.process_next())
            self.assertEqual(read_marker(self.workflow.output).edition_date, str(EARLIER))
            self.assertTrue(self.workflow.process_next())
            self.assertEqual(self.get_status()["status"], "ready_for_review")
            self.collect.assert_called_once()
            self.analyze.assert_called_once()
            self.assertEqual(self.analyze.call_args.kwargs["model"], "deepseek-v4-pro")
            swap.assert_called_once()

        app = create_app(restored)
        client = app.test_client()
        preview = client.get(self.issue_url("/preview?version=1", day=EARLIER))
        self.assertIn("确认发布", preview.text)
        self.assertEqual(self.post(self.issue_url("/retry", day=EARLIER), client=client, version=1).status_code, 409)
        self.assertEqual(self.confirm_publication(day=EARLIER, client=client).status_code, 303)
        self.assertEqual(self.post(self.issue_url("/resume"), client=client).status_code, 303)
        self.assertTrue(restored.process_next())
        self.assertTrue(restored.process_next())
        self.assertEqual(self.get_status(client, day=EARLIER)["status"], "published")
        self.assertEqual(self.get_status(client)["status"], "ready_for_review")
        self.assertEqual(self.analyze.call_args.kwargs["model"], "deepseek-v4-pro")

    def test_snapshot_of_published_issue_waits_for_explicit_backup_confirmation(self):
        self.prepare_approval()
        self.assertEqual(self.confirm_publication().status_code, 303)
        self.assertTrue(self.workflow.process_next())
        snapshot = self.root / "backups" / str(LATEST)
        root = self.root / "restored"
        restored = DraftWorkflow(root / self.workflow.db_path.name, root / "public" / "index.html")
        restored.output.parent.mkdir(parents=True)
        copyfile(snapshot / "index.html", restored.output)
        copyfile(snapshot / "ai_signal.sqlite3", restored.db_path)
        app = create_app(restored)
        client = app.test_client()
        detail = client.get(self.issue_url())
        self.assertIn("确认补备份", detail.text)
        self.assertNotIn("data-status-url", detail.text)
        self.assertFalse(restored.process_next())
        self.assertFalse((root / "backups").exists())
        self.assertEqual(self.post(self.issue_url("/retry"), client=client, version=1).status_code, 303)
        with patch("ai_signal.publish.write_text_atomically") as swap:
            self.assertTrue(restored.process_next())
            swap.assert_not_called()
        self.assertEqual(self.get_status(client)["publication"]["backup_status"], "complete")
        self.assertEqual(verify_snapshot(root / "backups" / str(LATEST)), verify_snapshot(snapshot))
        self.collect.assert_not_called()
        self.analyze.assert_not_called()

    def test_next_cli_edition_fills_previous_manual_snapshot_and_updates_receipt(self):
        self.prepare_approval(day=EARLIER)
        self.assertEqual(self.confirm_publication(day=EARLIER).status_code, 303)
        with patch("ai_signal.publish.backup_published", side_effect=OSError("模拟上一期备份失败")):
            self.assertTrue(self.workflow.process_next())
        marker = read_marker(self.workflow.output)
        original = self.workflow.output.read_bytes()
        self.assertEqual(self.get_status(day=EARLIER)["publication"]["backup_status"], "failed")
        code, _, error = self.invoke_publish()
        self.assertEqual(code, 0, error)
        previous = self.root / "backups" / str(EARLIER)
        self.assertEqual((previous / "index.html").read_bytes(), original)
        self.assertEqual(verify_snapshot(previous), marker)
        self.assertEqual(self.get_status(day=EARLIER)["publication"]["backup_status"], "complete")
        self.assertEqual(read_marker(self.workflow.output).edition_date, str(LATEST))
        self.collect.assert_called_once()
        self.analyze.assert_called_once()

    def test_existing_manual_task_makes_cli_skip_without_collect_or_analysis(self):
        self.enqueue()
        for state in ("queued", "failed", "ready_for_review", "waiting_publish"):
            with self.subTest(state=state):
                if state == "failed":
                    self.analyze.side_effect = ValueError("模拟整理失败")
                    self.assertTrue(self.workflow.process_next())
                elif state == "ready_for_review":
                    self.analyze.side_effect = make_draft_with_usage
                    attempts = len(self.get_status()["attempts"])
                    self.assertEqual(self.post(self.issue_url("/retry"), attempts=attempts).status_code, 303)
                    self.assertTrue(self.workflow.process_next())
                elif state == "waiting_publish":
                    self.assertEqual(self.confirm_publication().status_code, 303)
                before = (self.collect.call_count, self.analyze.call_count)
                self.assertEqual(self.get_status()["status"], state)
                code, stdout, stderr = self.invoke_publish()
                self.assertEqual(code, 0, stderr)
                self.assertIn("由人工处理，已跳过", stdout)
                self.assertEqual((self.collect.call_count, self.analyze.call_count), before)
                self.assertFalse(self.workflow.output.exists())
        with self.workflow.read_database() as db:
            self.assertEqual([row["outcome"] for row in db.execute("SELECT outcome FROM runs")], ["skipped_manual"] * 4)
        self.assertTrue(self.workflow.process_next())
        page = self.workflow.output.read_bytes()
        code, stdout, stderr = self.invoke_publish()
        self.assertEqual(code, 0, stderr)
        self.assertIn("正式首页已是", stdout)
        self.assertEqual(self.workflow.output.read_bytes(), page)
        self.collect.assert_called_once()
        self.assertEqual(self.analyze.call_count, 2)

    def test_cli_claims_first_and_workbench_reuses_automatic_task(self):
        collecting, release = Event(), Event()
        self.workflow.set_default_model("deepseek-v4-pro")

        def hold_collection(day, target, *, settings=None):
            collecting.set()
            if not release.wait(10):
                raise TimeoutError("等待测试采集超时")
            make_candidates(day, target)

        self.collect.side_effect = hold_collection
        with ThreadPoolExecutor(max_workers=1) as pool:
            run = pool.submit(self.invoke_publish)
            try:
                self.assertTrue(collecting.wait(5))
                self.workflow.set_default_model("deepseek-flash")
                self.enqueue()
                self.enqueue()
                state = self.get_status()
                self.assertEqual((state["initiated_by"], state["status"], state["stage"], state["pending"]),
                                 ("automatic", "running", "collect", None))
                with self.assertRaises(PublicationBusy):
                    self.workflow.process_next()
            finally:
                release.set()
            code, _, error = run.result(timeout=10)
        self.assertEqual(code, 0, error)
        state = self.get_status()
        self.assertEqual((state["initiated_by"], state["status"], state["automatic_backup"]),
                         ("automatic", "published", "complete"))
        self.assertFalse(self.workflow.process_next())
        self.collect.assert_called_once()
        self.analyze.assert_called_once()
        self.assertEqual(self.analyze.call_args.kwargs["model"], "deepseek-v4-pro")

    def test_failed_automatic_publish_reloads_default_and_reuses_candidates(self):
        self.publish_previous_edition()
        previous_page = self.workflow.output.read_bytes()
        self.workflow.set_default_model("deepseek-v4-pro")
        self.analyze.side_effect = ValueError("DeepSeek 请求失败（HTTP 400）")

        code, _, error = self.invoke_publish()
        self.assertEqual(code, 1, error)
        self.assertIn("analyze 阶段", error)
        self.assertEqual(self.get_status()["status"], "failed")
        self.assertEqual(self.workflow.output.read_bytes(), previous_page)
        self.assertEqual(self.workflow.get_task(LATEST)["requested_model"], "deepseek-v4-pro")

        self.assertEqual(self.post("/settings/deepseek", model="deepseek-flash").status_code, 303)
        self.analyze.side_effect = make_draft_with_usage
        code, _, error = self.invoke_publish()
        self.assertEqual(code, 0, error)
        self.assertEqual([call.kwargs["model"] for call in self.analyze.call_args_list],
                         ["deepseek-v4-pro", "deepseek-flash"])
        self.collect.assert_called_once()
        self.assertEqual(self.get_status()["status"], "published")
        self.assertEqual(verify_snapshot(self.root / "backups" / str(LATEST)), read_marker(self.workflow.output))

    def test_automatic_invalid_model_config_records_safe_failure_and_can_publish_after_fix(self):
        invalid_model = f"invalid/{KEY}"
        with patch.dict(os.environ, {"DEEPSEEK_MODEL": invalid_model}):
            code, _, error = self.invoke_publish()
        self.assertEqual(code, 1, error)
        self.assertIn("DEEPSEEK_MODEL 配置无效", error)
        self.assertNotIn(KEY, error)
        self.assertFalse(self.workflow.output.exists())
        self.collect.assert_not_called()
        self.analyze.assert_not_called()

        self.open_app()
        failed = self.get_status()
        self.assertIsNotNone(failed)
        self.assertEqual((failed["initiated_by"], failed["status"], failed["error"]),
                         ("automatic", "failed", "deepseek_invalid_model_config"))
        listing = self.client.get("/issues?status=failed").text
        detail = self.client.get(self.issue_url()).text
        self.assertIn(f'href="{self.issue_url()}?status=failed"', listing)
        self.assertIn("DEEPSEEK_MODEL 配置无效", detail)
        self.assertNotIn(KEY, listing + detail + json.dumps(failed))
        with self.workflow.read_database() as db:
            run = db.execute("SELECT status, error FROM runs").fetchone()
            self.assertEqual(run["status"], "failed")
            self.assertIn("DEEPSEEK_MODEL 配置无效", run["error"])
            self.assertNotIn(KEY, run["error"])
        self.assertIsNone(self.workflow.get_task(LATEST)["requested_model"])

        with patch.dict(os.environ, {"DEEPSEEK_MODEL": "deepseek-flash"}):
            code, _, error = self.invoke_publish()
        self.assertEqual(code, 0, error)
        self.collect.assert_called_once()
        self.analyze.assert_called_once()
        self.assertEqual(self.analyze.call_args.kwargs["model"], "deepseek-flash")
        self.assertEqual((self.get_status()["status"], self.get_status()["error"]), ("published", None))

    def test_default_model_and_queued_selection_survive_duplicate_submission_and_restart(self):
        settings = "/settings/deepseek"
        with patch.dict(os.environ, {"DEEPSEEK_MODEL": "deepseek-chat"}):
            self.assertIn("deepseek-chat", self.client.get(settings).text)
            self.assertEqual(self.client.post(settings, data={"model": "deepseek-v4-pro"}).status_code, 403)
            self.assertEqual(self.post(settings, model="deepseek-v4-pro").status_code, 303)
            self.assertEqual(self.post(settings, model="invalid").status_code, 400)
            self.assertIn('<strong id="effective-model">deepseek-v4-pro</strong>', self.client.get(settings).text)
            self.assertEqual(self.post(date=str(LATEST), model="invalid").status_code, 400)
            self.assertIsNone(self.workflow.get_task(LATEST))
            self.enqueue()
            self.assertEqual(self.post(settings, model="deepseek-flash").status_code, 303)
            self.assertEqual(self.post(date=str(LATEST), model="deepseek-flash").status_code, 303)
            self.assertEqual(self.workflow.get_task(LATEST)["requested_model"], "deepseek-v4-pro")
            self.open_app()
            code, stdout, stderr = self.invoke_publish()
            self.assertEqual(code, 0, stderr)
            self.assertIn("由人工处理，已跳过", stdout)
            self.analyze.assert_not_called()
            self.assertTrue(self.workflow.process_next())
            self.assertEqual(self.analyze.call_args.kwargs["model"], "deepseek-v4-pro")
            self.assertIn('<strong id="effective-model">deepseek-flash</strong>', self.client.get(settings).text)
            self.assertEqual(self.post(settings, model="").status_code, 303)
            self.assertIn('<strong id="effective-model">deepseek-chat</strong>', self.client.get(settings).text)

    def test_validation_retry_only_switches_when_explicit_and_preserves_candidate_and_version(self):
        self.workflow.set_default_model("deepseek-v4-pro")
        self.assertEqual(self.post(date=str(LATEST), model="deepseek-flash").status_code, 303)
        retry = self.issue_url("/retry")
        with patch("ai_signal.draft_workflow.write_text_atomically", side_effect=OSError("fixture validation failure")):
            self.assertTrue(self.workflow.process_next())
            failed = self.workflow.get_task(LATEST)
            self.assertEqual((failed["current_stage"], failed["draft_version"]), ("validate", 0))
            self.assertEqual(self.analyze.call_args.kwargs["model"], "deepseek-flash")
            self.assertEqual(self.post(retry, attempts=len(failed["attempts"]), switch_model="1",
                                       model="deepseek-flash").status_code, 400)
            with patch.dict(os.environ, {"DEEPSEEK_MODEL": ""}):
                self.workflow.set_default_model(None)
            with patch.dict(os.environ, {"DEEPSEEK_MODEL": "invalid/model"}):
                self.assertEqual(self.post(retry, attempts=len(failed["attempts"]),
                                           displayed_default="deepseek-flash").status_code, 303)
                self.assertTrue(self.workflow.process_next())
            self.analyze.assert_called_once()
        failed = self.workflow.get_task(LATEST)
        self.assertEqual(self.post(retry, attempts=len(failed["attempts"]), switch_model="1",
                                   model="deepseek-v4-pro").status_code, 303)
        self.open_app()
        self.assertTrue(self.workflow.process_next())
        self.collect.assert_called_once()
        self.assertEqual([call.kwargs["model"] for call in self.analyze.call_args_list],
                         ["deepseek-flash", "deepseek-v4-pro"])
        self.assertEqual((self.get_status()["status"], self.get_status()["version"]), ("ready_for_review", 1))
        self.assertEqual(self.post(self.issue_url("/regenerate"), version=1, model="deepseek-flash").status_code, 303)
        self.assertTrue(self.workflow.process_next())
        self.assertEqual(self.analyze.call_args.kwargs["model"], "deepseek-flash")
        self.assertEqual(self.get_status()["version"], 2)
        self.collect.assert_called_once()

    def test_stale_displayed_default_conflicts_before_start_retry_and_regenerate(self):
        settings = "/settings/deepseek"
        tab_b = self.app.test_client()
        self.assertEqual(tab_b.get(settings).status_code, 200)
        flash, pro = "deepseek-flash", "deepseek-v4-pro"
        self.assertEqual(self.post(settings, client=tab_b, model=flash).status_code, 303)
        shown = self.client.get("/issues/calendar").json["model"]["model"]
        self.assertIn(f'name="displayed_default" value="{shown}"', self.client.get(self.issue_url()).text)
        self.assertEqual(self.post(settings, client=tab_b, model=pro).status_code, 303)

        def reject(url, **fields):
            before = self.workflow.get_task(LATEST)
            calls = self.analyze.call_count
            rejected = self.post(url, displayed_default=shown, **fields)
            self.assertEqual(rejected.status_code, 409)
            self.assertIn("默认模型已从 Flash 改为 Pro，请核对后重新提交", rejected.text)
            self.assertEqual(self.workflow.get_task(LATEST), before)
            self.assertFalse(self.workflow.process_next())
            self.assertEqual(self.analyze.call_count, calls)

        reject("/issues", date=str(LATEST))
        self.assertEqual(self.post(date=str(LATEST), displayed_default=shown, model=flash).status_code, 303)
        self.analyze.side_effect = ValueError("fixture analysis failure")
        self.assertTrue(self.workflow.process_next())
        attempts = len(self.get_status()["attempts"])
        retry = self.issue_url("/retry")
        reject(retry, attempts=attempts)
        self.analyze.side_effect = make_draft_with_usage
        self.assertEqual(self.post(retry, attempts=attempts, displayed_default=pro).status_code, 303)
        self.assertEqual(self.post(settings, client=tab_b, model=flash).status_code, 303)
        self.open_app()
        self.assertTrue(self.workflow.process_next())
        self.assertEqual(self.analyze.call_args.kwargs["model"], pro)

        self.assertIn(f'name="displayed_default" value="{flash}"', self.preview().text)
        self.workflow.set_default_model(pro)
        regenerate = self.issue_url("/regenerate")
        reject(regenerate, version=1)
        self.assertEqual(self.post(regenerate, version=1, displayed_default=pro).status_code, 303)
        self.assertTrue(self.workflow.process_next())
        self.assertEqual(self.analyze.call_args.kwargs["model"], pro)

    def test_model_settings_invalid_restore_preserves_saved_value_and_explicit_start(self):
        settings = "/settings/deepseek"
        with patch.dict(os.environ, {"DEEPSEEK_MODEL": "invalid/model"}):
            self.assertEqual(self.client.get("/issues/calendar").json["model"]["source"], "invalid")
            self.assertIn("默认配置无效", self.client.get(self.issue_url()).text)
            self.assertIn('id="start-production" class="btn btn-primary" type="submit" disabled',
                          self.client.get(self.issue_url()).text)
            self.assertIn("前往模型设置", self.client.get(self.issue_url()).text)
            self.assertEqual(self.post(date=str(LATEST)).status_code, 400)
            self.assertEqual(self.post(date=str(LATEST), model="deepseek-v4-pro").status_code, 303)
            self.assertEqual(self.post(settings, model="deepseek-flash").status_code, 303)
            failed = self.post(settings, model="")
            self.assertEqual(failed.status_code, 400)
            self.assertIn('<strong id="effective-model">deepseek-flash</strong>', failed.text)
            self.assertNotIn("invalid/model", failed.text)
            self.assertEqual(self.client.get("/issues/calendar").json["model"]["label"], "Flash")
            self.open_app()
            self.assertTrue(self.workflow.process_next())
        self.assertEqual(self.analyze.call_args.kwargs["model"], "deepseek-v4-pro")

    def test_restored_unfinished_stage_does_not_start_timers(self):
        with closing(sqlite3.connect(self.workflow.db_path)) as db:
            db.row_factory = sqlite3.Row
            records = TaskRecords(db, str(LATEST))
            with db:
                records.create("manual")
            records.start("analyze", None)
            with db:
                db.execute("UPDATE production_tasks SET restore_hold = 1 WHERE edition_date = ?", (str(LATEST),))
        detail = self.client.get(self.issue_url()).text
        self.assertEqual(detail.count("恢复前未结束"), 2)
        self.assertNotIn("data-start=", detail)

    def test_model_migration_keeps_legacy_queue_and_resolves_at_new_request(self):
        self.publish_previous_edition()
        page = self.workflow.output.read_bytes()
        self.enqueue()
        with closing(sqlite3.connect(self.workflow.db_path)) as db, db:
            db.executescript("""
                ALTER TABLE production_tasks DROP COLUMN requested_model;
                ALTER TABLE production_tasks DROP COLUMN explicit_model;
                DROP TABLE model_settings;
            """)
        with patch.dict(os.environ, {"DEEPSEEK_MODEL": "deepseek-chat"}):
            self.open_app()
            self.open_app()
            task = self.workflow.get_task(LATEST)
            self.assertEqual((task["pending_action"], task["restore_hold"], task["requested_model"]),
                             ("start", 0, None))
            self.assertTrue(self.workflow.process_next())
            self.assertEqual(self.analyze.call_args.kwargs["model"], "deepseek-chat")
            self.assertEqual(self.workflow.get_task(LATEST)["requested_model"], "deepseek-chat")
        self.assertEqual(self.workflow.output.read_bytes(), page)

    def test_v2_2_storage_migration_keeps_existing_draft_and_foreign_keys(self):
        draft = self.prepare_approval()
        with closing(sqlite3.connect(self.workflow.db_path)) as db:
            db.executescript("""
                DROP TABLE publication_approvals;
                ALTER TABLE production_tasks DROP COLUMN automatic_status;
                ALTER TABLE production_tasks DROP COLUMN automatic_stage;
                ALTER TABLE production_tasks DROP COLUMN automatic_backup;
                ALTER TABLE runs DROP COLUMN outcome;
            """)
        self.open_app()
        self.open_app()
        self.assertEqual(self.workflow.read_draft(LATEST, 1), draft)
        self.assertEqual(self.preview().status_code, 200)
        with self.workflow.read_database() as db:
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])
        self.assertEqual(self.confirm_publication().status_code, 303)
        self.assertTrue(self.workflow.process_next())
        self.assertEqual(self.get_status()["status"], "published")
        self.collect.assert_not_called()
        self.analyze.assert_not_called()

    def test_next_edition_background_worker_uses_shared_lock_and_keeps_formal_files(self):
        self.publish_previous_edition()
        marker = read_marker(self.workflow.output)
        snapshot = self.root / "backups" / str(EARLIER)
        formal_bytes = {file: file.read_bytes() for file in [self.workflow.output, *snapshot.iterdir()]}
        entered, release = Event(), Event()

        def slow_collection(day, target, *, settings=None):
            entered.set()
            if not release.wait(10):
                raise TimeoutError("等待离线采集超时")
            make_candidates(day, target)

        self.collect.side_effect = slow_collection
        second_tab = self.app.test_client()
        second_tab.get("/")
        worker = self.app.extensions["workbench_worker"]
        lock = self.workflow.db_path.with_name(f".{self.workflow.db_path.name}.publish.lock")
        with worker:
            with publication_lock(lock):
                self.enqueue()
                self.assertEqual(self.post(date=str(LATEST), client=second_tab).status_code, 303)
                self.assertEqual(self.get_status()["status"], "queued")
                self.collect.assert_not_called()
            try:
                self.assertTrue(entered.wait(5))
                self.assertEqual(self.get_status(second_tab)["stage"], "collect")
                detail = second_tab.get(self.issue_url())
                self.assertIn("data-status-url", detail.text)
                self.assertIn("执行中", detail.text)
                self.assertEqual(self.post(date=str(LATEST), client=second_tab).status_code, 303)
                with self.assertRaises(PublicationBusy):
                    publish(LATEST, self.workflow.db_path, self.workflow.output)
            finally:
                release.set()
            issue = self.wait_status("ready_for_review")

        self.collect.assert_called_once()
        self.analyze.assert_called_once()
        self.assertEqual(issue["version"], 1)
        self.assertEqual(issue["metrics"]["collect"]["sections"]["github"]["archive"]["validated_hours"], 24)
        self.assertEqual(issue["metrics"]["analyze"]["usage"], {"total_tokens": 35})
        preview = self.preview()
        self.assertEqual(preview.status_code, 200)
        for content in ("待审草稿", "新增 Stars", "适用人群", "全球时事政治", "全球科技", "https://github.com/"):
            self.assertIn(content, preview.text)
        self.assertEqual(read_marker(self.workflow.output), marker)
        self.assertEqual({file: file.read_bytes() for file in formal_bytes}, formal_bytes)
        self.assertEqual(self.client.get("/").text.count(f'datetime="{LATEST}"'), 1)
        with closing(sqlite3.connect(self.workflow.db_path)) as db:
            self.assertEqual(db.execute("SELECT edition_date, published_at_utc FROM editions").fetchall(),
                             [(str(EARLIER), marker.published_at)])

    def test_regeneration_is_versioned_preserves_candidates_and_rejects_stale_actions(self):
        self.enqueue()
        self.assertTrue(self.workflow.process_next())
        task = self.workflow.get_task(LATEST)
        root = Path(task["artifact_root"])
        old = {root / row["artifact_path"]: (root / row["artifact_path"]).read_bytes()
               for row in task["active_artifacts"].values()}
        url = self.issue_url("/regenerate")
        self.assertEqual(self.post(url, version=1).status_code, 303)
        self.assertEqual(self.post(url, version=1).status_code, 303)
        self.assertEqual(self.get_status()["version"], 1)
        self.assertEqual(self.preview().status_code, 409)
        self.assertTrue(self.workflow.process_next())
        self.assertEqual(self.get_status()["version"], 2)
        self.assertEqual(self.preview(1).status_code, 409)
        self.assertEqual(self.preview(2).status_code, 200)
        self.assertEqual(self.post(url, version=1).status_code, 409)
        self.assertFalse(self.workflow.process_next())
        self.collect.assert_called_once()
        self.assertEqual(self.analyze.call_count, 2)
        self.assertEqual({file: file.read_bytes() for file in old}, old)

    def test_render_errors_retry_history_and_preserve_version_when_regeneration_fails(self):
        errors = (
            (DeepSeekErrorCode.MISSING_KEY, "缺少 DeepSeek API Key"),
            (DeepSeekErrorCode.AUTH_FAILED, "DeepSeek 鉴权失败。请在模型设置中更换并测试 API Key 后重试。"),
            (DeepSeekErrorCode.INSUFFICIENT_BALANCE, "DeepSeek 余额不足"),
            (DeepSeekErrorCode.TEMPORARY_FAILURE, "DeepSeek 暂时无法完成请求"),
        )
        self.enqueue()
        for code, text in errors:
            with self.subTest(code=code):
                self.analyze.side_effect = DeepSeekError(code, "fixture-sensitive-response")
                self.assertTrue(self.workflow.process_next())
                issue = self.get_status()
                self.assertEqual(issue["error"], code.value)
                self.assertIn(text, self.client.get(self.issue_url()).text)
                self.assertNotIn("fixture-sensitive-response", str(issue))
                attempts = len(issue["attempts"])
                self.assertEqual(self.post(self.issue_url("/retry"), attempts=attempts).status_code, 303)
        self.analyze.side_effect = make_draft
        self.assertTrue(self.workflow.process_next())
        self.assertEqual(self.get_status()["version"], 1)
        self.assertEqual(self.post(self.issue_url("/regenerate"), version=1).status_code, 303)
        self.analyze.side_effect = DeepSeekError(DeepSeekErrorCode.INSUFFICIENT_BALANCE, "fixture-sensitive-response")
        self.assertTrue(self.workflow.process_next())
        failed = self.get_status()
        self.assertEqual((failed["status"], failed["version"]), ("failed", 1))
        self.assertEqual(self.post(self.issue_url("/retry"), attempts=attempts).status_code, 409)
        self.assertEqual(failed["validation"]["state"], "not_entered")
        self.assertEqual(failed["validation"]["version"], 1)
        self.assertIn("本次未进入校验", self.client.get(self.issue_url()).text)
        self.assertIn("上次校验通过版本", self.client.get(self.issue_url()).text)
        self.assertIn("history", failed["ai_usage"])
        self.open_app()
        old = self.preview(1)
        self.assertEqual(old.status_code, 200)
        self.assertIn("上一次已校验草稿", old.text)
        self.assertNotIn('id="confirm-publication"', old.text)
        self.assertEqual(self.post(self.issue_url("/publish"), version=1).status_code, 409)
        self.collect.assert_called_once()
        with self.workflow.read_database() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM publication_approvals").fetchone()[0], 0)
            self.assertEqual(tuple(db.execute(
                "SELECT edition_date, version FROM verified_drafts"
            ).fetchone()), (str(LATEST), 1))

    def test_interrupted_regeneration_legacy_chain_and_tampered_old_draft(self):
        self.enqueue()
        self.workflow.process_next()
        task = self.workflow.get_task(LATEST)
        active = task["active_artifacts"]
        root = Path(task["artifact_root"])
        self.assertIsNotNone(active["validate"]["summary"].get("elapsed_seconds"))

        # Reproduce a pre-migration validation manifest and stage summary.
        report = root / active["validate"]["artifact_path"]
        manifest = json.loads(report.read_bytes())
        del manifest["version"], manifest["elapsed_seconds"]
        write_text_atomically(report, json.dumps(manifest))
        with closing(sqlite3.connect(self.workflow.db_path)) as db, db:
            db.execute("DROP TABLE verified_drafts")
            db.execute("UPDATE production_attempts SET sha256 = ?, summary_json = ?, finished_at_utc = started_at_utc WHERE id = ?",
                       (file_sha(report), json.dumps(manifest["sections"]), active["validate"]["id"]))
        self.open_app()
        self.assertIn("少于 1 秒", self.client.get(self.issue_url()).text)
        self.assertEqual(self.post(self.issue_url("/regenerate"), version=1).status_code, 303)
        with patch("ai_signal.production.analyze", side_effect=SystemExit(23)), self.assertRaises(SystemExit):
            self.workflow.process_next()
        self.open_app()
        self.assertTrue(self.workflow.process_next())
        self.assertEqual(self.get_status()["status"], "interrupted")
        self.assertEqual(self.preview(1).status_code, 200)
        self.assertEqual(self.post(self.issue_url("/publish"), version=1).status_code, 409)

        (root / active["analyze"]["artifact_path"]).write_bytes(b"{}")
        rejected = self.preview(1)
        self.assertEqual(rejected.status_code, 409)
        self.assertIn("草稿产物无法核对", rejected.text)
        self.assertFalse(self.workflow.output.exists())

    def test_regeneration_validation_stage_separates_previous_result_and_current_failure(self):
        self.enqueue()
        self.assertTrue(self.workflow.process_next())
        self.assertEqual(self.post(self.issue_url("/regenerate"), version=1).status_code, 303)
        self.assertEqual(self.get_status()["validation"]["state"], "waiting")
        self.assertFalse(self.get_status()["validation"]["sections"])
        analysis_started, finish_analysis = Event(), Event()
        validation_started, finish_validation = Event(), Event()

        def delayed_analysis(candidates, output, *, model=None, settings=None):
            analysis_started.set()
            self.assertTrue(finish_analysis.wait(10))
            return make_draft_with_usage(candidates, output, model=model)

        def fail_validation(*_):
            validation_started.set()
            self.assertTrue(finish_validation.wait(10))
            raise OSError("fixture validation write failure")

        with (patch("ai_signal.production.analyze", side_effect=delayed_analysis),
              patch("ai_signal.draft_workflow.write_text_atomically", side_effect=fail_validation),
              ThreadPoolExecutor(max_workers=1) as executor):
            finished = executor.submit(self.workflow.process_next)
            try:
                self.assertTrue(analysis_started.wait(5))
                self.assertEqual(self.get_status()["validation"]["state"], "waiting")
                self.assertIn("等待校验", self.client.get(self.issue_url()).text)
                finish_analysis.set()
                self.assertTrue(validation_started.wait(5))
                running = self.get_status()
                self.assertEqual((running["pending"], running["stage"]), ("regenerate", "validate"))
                self.assertEqual(running["latest"]["validate"]["status"], "running")
                card = self.client.get(self.issue_url()).text.split('id="stage-validate"', 1)[1]
                self.assertIn("进行中", card)
                self.assertIn("上次通过 · 草稿 v1", card)
                self.assertEqual(card.count("data-start="), 2)
            finally:
                finish_analysis.set()
                finish_validation.set()
            self.assertTrue(finished.result(timeout=10))
        failed = self.get_status()
        self.assertEqual(failed["validation"]["state"], "failed")
        self.assertGreater(failed["latest"]["validate"]["summary"]["elapsed_seconds"], 0)
        card = self.client.get(self.issue_url()).text.split('id="stage-validate"', 1)[1]
        self.assertIn("校验失败", card)
        self.assertIn("上次通过 · 草稿 v1", card)
        self.assertNotIn("data-start=", card)
        self.assertIn("只读", self.preview(1).text)
        self.assertEqual(self.post(self.issue_url("/publish"), version=1).status_code, 409)
        self.assertFalse(self.workflow.output.exists())

    def test_attempt_uses_request_totals_for_all_token_fields_and_preserves_unknowns(self):
        self.analyze.side_effect = analyze
        transport = httpx.Client
        first = {"prompt_tokens": 8, "completion_tokens": 2, "prompt_cache_hit_tokens": 0}
        second = {"prompt_tokens": 10, "completion_tokens": 5, "prompt_cache_hit_tokens": 0}
        for number, first_usage in enumerate((first, None), 1):
            with self.subTest(first_usage=first_usage):
                responses = iter((
                    httpx.Response(429, headers={"Retry-After": "0"}, json={"usage": first_usage}),
                    httpx.Response(200, json={**completion(fixture("reply.json")).json(), "usage": second}),
                ))
                def client(**options):
                    return transport(transport=httpx.MockTransport(lambda _: next(responses)), **options)

                with (patch.dict(os.environ, {"DEEPSEEK_MODEL": ""}),
                      patch("ai_signal.analysis.httpx.Client", side_effect=client), redirect_stdout(io.StringIO())):
                    if number == 1:
                        self.enqueue()
                    else:
                        self.assertEqual(self.post(self.issue_url("/regenerate"), version=1).status_code, 303)
                    self.assertTrue(self.workflow.process_next())
                usage = self.get_status()["latest"]["analyze"]["request_usage"]
                self.assertEqual(usage["count"], 2)
                card = self.client.get(self.issue_url()).text.split(f'id="attempt-analyze-{number}"', 1)[1]
                if first_usage:
                    self.assertEqual(usage["totals"], {"prompt_tokens": 18, "completion_tokens": 7, "total_tokens": 25,
                                                       "prompt_cache_hit_tokens": 0, "prompt_cache_miss_tokens": 18})
                    self.assertEqual(usage["incomplete"], [])
                    self.assertIn("<dt>总 Token</dt><dd>25</dd>", card)
                else:
                    self.assertEqual(usage["totals"]["total_tokens"], 15)
                    self.assertEqual(set(usage["incomplete"]), set(usage["totals"]))
                    self.assertIn("<dt>输入 Token</dt><dd>10（部分待确认）</dd>", card)

    def test_validation_commit_recovers_version_and_elapsed_time_together(self):
        self.enqueue()
        with closing(sqlite3.connect(self.workflow.db_path)) as db, db:
            db.execute("CREATE TRIGGER fail_version BEFORE INSERT ON verified_drafts "
                       "BEGIN SELECT RAISE(ABORT, 'fixture failure'); END")
        with self.assertRaises(sqlite3.IntegrityError):
            self.workflow.process_next()
        issue = self.get_status()
        self.assertEqual((issue["status"], issue["stage"], issue["version"]), ("running", "validate", 0))
        with closing(sqlite3.connect(self.workflow.db_path)) as db, db:
            db.execute("DROP TRIGGER fail_version")
        self.open_app()
        self.assertTrue(self.workflow.process_next())
        ready = self.get_status()
        self.assertEqual((ready["status"], ready["version"]), ("ready_for_review", 1))
        self.assertGreater(ready["latest"]["validate"]["summary"]["elapsed_seconds"], 0)
        self.assertEqual(self.preview(1).status_code, 200)
        self.assertFalse(self.workflow.process_next())
        self.analyze.assert_called_once()
        self.collect.assert_called_once()
        self.assertFalse(self.workflow.output.exists())

    def test_analysis_diagnostics_survive_restart_and_retry_without_touching_publication(self):
        self.publish_previous_edition()
        previous = self.workflow.output.read_bytes()
        snapshot = self.root / "backups" / str(EARLIER)
        backup = {file.name: file.read_bytes() for file in snapshot.iterdir()}
        self.analyze.side_effect = analyze
        private = "private-fixture-response-marker"
        invalid_citation = fixture("reply.json")
        invalid_citation["sections"]["github"]["items"][0]["source_ids"] = [private]
        cases = (
            ("invalid_http_json", httpx.Response(200, content=f"{{{private}".encode()),
             "analysis_invalid_response", None),
            ("invalid_json", completion(f"{{bad {private} {KEY}"), "analysis_invalid_response", USAGE),
            ("truncated", completion(f"{{bad {private}", finish="length"), "analysis_invalid_response", USAGE),
            ("citation", completion(invalid_citation), "analysis_validation_failed", USAGE),
            ("write", completion(fixture("reply.json")), "analysis_output_write_failed", USAGE),
            ("artifact", completion(fixture("reply.json")), "analysis_artifact_invalid", USAGE),
            ("no_usage", httpx.Response(200, json={
                "model": private, "choices": [{"finish_reason": "stop", "message": {"content": " "}}],
            }), "analysis_invalid_response", None),
        )
        requests = []
        self.enqueue()
        client_class = httpx.Client

        def use_response(**options):
            def respond(request):
                requests.append(request)
                return response

            return client_class(transport=httpx.MockTransport(respond), **options)

        def corrupt_analysis(path, _content):
            write_text_atomically(path, f"{{{private}")

        with (patch.dict(os.environ, {"DEEPSEEK_MODEL": ""}),
              patch("ai_signal.analysis.httpx.Client", side_effect=use_response), redirect_stdout(io.StringIO())):
            for number, (scenario, response, code, expected_usage) in enumerate(cases, 1):
                with self.subTest(scenario=scenario):
                    write_fault = nullcontext()
                    if scenario == "write":
                        write_fault = patch("ai_signal.analysis.write_text_atomically",
                                            side_effect=OSError(f"D:/private/{private} {KEY}"))
                    elif scenario == "artifact":
                        write_fault = patch("ai_signal.analysis.write_text_atomically", side_effect=corrupt_analysis)
                    with write_fault:
                        self.assertTrue(self.workflow.process_next())
                    failed = self.get_status()
                    self.open_app()
                    self.assertEqual(self.get_status(), failed)
                    self.assertEqual((failed["status"], failed["stage"], failed["error"]), ("failed", "analyze", code))
                    attempt = failed["latest"]["analyze"]
                    self.assertEqual(attempt["number"], number)
                    diagnostics = attempt["summary"]
                    self.assertEqual((diagnostics["model"], diagnostics["attempts"], diagnostics["usage"]),
                                     ("deepseek-flash", 1, expected_usage))
                    self.assertGreaterEqual(diagnostics["elapsed_seconds"], 0)
                    html = self.client.get(self.issue_url()).text
                    self.assertIn(code, html)
                    self.assertIn(f"最近一次整理 · 第 {number} 次", html)
                    if scenario == "truncated":
                        self.assertEqual(diagnostics["finish_reason"], "length")
                        self.assertIn("输出截断", html)
                    if scenario == "citation":
                        self.assertEqual((diagnostics["validation_check"], diagnostics["validation_section"]),
                                         ("sources", "github"))
                        self.assertIn("来源不属于该条已选候选", html)
                        self.assertEqual(diagnostics["validation_item"], 1)
                    if expected_usage is None:
                        self.assertIn("<dt>总 Token</dt><dd>待确认</dd>", html)
                    else:
                        self.assertIn(f"<dt>总 Token</dt><dd>{USAGE['total_tokens']}</dd>", html)
                    for value in (private, KEY, str(self.root)):
                        self.assertNotIn(value, html + json.dumps(failed))
                        self.assertNotIn(value.encode(), self.workflow.db_path.read_bytes())
                    self.assertEqual(self.workflow.output.read_bytes(), previous)
                    self.assertEqual(self.post(self.issue_url("/retry"), attempts=len(failed["attempts"])).status_code,
                                     303)

            response = completion(fixture("reply.json"))
            self.assertTrue(self.workflow.process_next())
        ready = self.get_status()
        self.assertEqual((ready["status"], ready["version"]), ("ready_for_review", 1))
        self.assertEqual([row["error"] for row in ready["attempts"] if row["stage"] == "analyze"],
                         [case[2] for case in cases] + [None])
        self.collect.assert_called_once()
        self.assertEqual(len(requests), len(cases) + 1)
        self.assertEqual(self.workflow.output.read_bytes(), previous)
        self.assertEqual({file.name: file.read_bytes() for file in snapshot.iterdir()}, backup)
        with self.workflow.read_database() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM editions").fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM publication_approvals").fetchone()[0], 0)

    def test_first_model_attempt_can_succeed_and_historical_failure_has_unknown_diagnostics(self):
        self.analyze.side_effect = analyze
        client_class = httpx.Client

        def mock_client(**options):
            return client_class(transport=httpx.MockTransport(lambda _: completion(fixture("reply.json"))), **options)

        self.enqueue()
        with (patch.dict(os.environ, {"DEEPSEEK_MODEL": ""}),
              patch("ai_signal.analysis.httpx.Client", side_effect=mock_client), redirect_stdout(io.StringIO())):
            self.assertTrue(self.workflow.process_next())
        status = self.get_status()
        self.assertEqual(status["status"], "ready_for_review")
        self.assertEqual(status["latest"]["analyze"]["summary"]["attempts"], 1)
        self.assertEqual(status["latest"]["analyze"]["summary"]["usage"], USAGE)
        self.collect.assert_called_once()
        self.analyze.assert_called_once()

        self.assertEqual(self.post(self.issue_url("/regenerate"), version=1).status_code, 303)
        self.analyze.side_effect = ValueError("旧阶段记录")
        self.assertTrue(self.workflow.process_next())
        self.open_app()
        status = self.get_status()
        self.assertEqual(status["latest"]["analyze"]["error"], "stage_failed")
        self.assertIsNone(status["latest"]["analyze"]["summary"])
        detail = self.client.get(self.issue_url()).text
        self.assertIn("本阶段执行失败", detail)
        newest = detail.split("最近一次整理 · 第 2 次", 1)[1]
        self.assertIn("<dt>模型</dt><dd>未知</dd>", newest)
        self.assertIn("<dt>总 Token</dt><dd>未知</dd>", newest)
        self.assertNotIn(f"<dt>总 Token</dt><dd>{USAGE['total_tokens']}</dd>", newest)
        self.assertFalse(self.workflow.output.exists())

    def test_received_usage_remains_visible_after_interruption_before_validation(self):
        self.analyze.side_effect = analyze
        client_class = httpx.Client

        def mock_client(**options):
            return client_class(transport=httpx.MockTransport(lambda _: completion(fixture("reply.json"))), **options)

        self.enqueue()
        with (patch.dict(os.environ, {"DEEPSEEK_MODEL": ""}),
              patch("ai_signal.analysis.httpx.Client", side_effect=mock_client),
              patch("ai_signal.analysis.assemble_brief", side_effect=SystemExit(23)), redirect_stdout(io.StringIO())):
            with self.assertRaises(SystemExit):
                self.workflow.process_next()
        self.open_app()
        self.assertTrue(self.workflow.process_next())
        issue = self.get_status()
        self.assertEqual((issue["status"], issue["error"]), ("interrupted", "incomplete_attempt"))
        summary = issue["latest"]["analyze"]["summary"]
        self.assertEqual((summary["model"], summary["attempts"], summary["usage"]), ("deepseek-flash", 1, USAGE))
        self.assertIn(f"<dt>总 Token</dt><dd>{USAGE['total_tokens']}</dd>", self.client.get(self.issue_url()).text)
        self.analyze.assert_called_once()
        self.assertFalse(self.workflow.output.exists())

    def test_temporary_diagnostics_write_failure_keeps_the_model_result(self):
        client_class = httpx.Client
        for valid in (True, False):
            with self.subTest(valid=valid):
                root = self.root / ("valid" if valid else "invalid")
                self.workflow = DraftWorkflow(root / "brief.sqlite3", root / "public" / "index.html")
                self.open_app()
                fixture_settings(self.workflow.db_path)
                self.analyze.side_effect = make_draft_with_usage
                self.publish_previous_edition()
                original_page = self.workflow.output.read_bytes()
                snapshots = root / "backups"
                original_snapshots = {file: file.read_bytes() for file in snapshots.rglob("*") if file.is_file()}
                self.enqueue()
                self.analyze.side_effect = analyze
                reply = fixture("reply.json")
                if not valid:
                    reply["sections"]["github"]["items"][0]["source_ids"] = ["unknown-source"]
                requests = []

                def respond(request):
                    requests.append(request)
                    return completion(reply)

                def mock_client(**options):
                    return client_class(transport=httpx.MockTransport(respond), **options)

                with (patch.dict(os.environ, {"DEEPSEEK_MODEL": ""}),
                      patch("ai_signal.analysis.httpx.Client", side_effect=mock_client),
                      patch.object(TaskRecords, "note_analysis_response",
                                   side_effect=[sqlite3.OperationalError("database is locked")]) as checkpoint,
                      redirect_stdout(io.StringIO())):
                    self.assertTrue(self.workflow.process_next())

                checkpoint.assert_called_once()
                self.assertFalse(self.workflow.process_next())
                self.assertEqual(len(requests), 1)
                self.analyze.assert_called_once()
                self.open_app()
                issue = self.get_status()
                self.assertEqual(issue["status"], "ready_for_review" if valid else "failed")
                attempt = issue["latest"]["analyze"]
                expected_error = None if valid else "analysis_validation_failed"
                self.assertEqual((issue["error"], attempt["error"]), (expected_error, expected_error))
                self.assertEqual((attempt["summary"]["attempts"], attempt["summary"]["usage"]), (1, USAGE))
                self.assertEqual(attempt["summary"]["model"], "deepseek-flash")
                detail = self.client.get(self.issue_url()).text
                self.assertIn(f"<dt>总 Token</dt><dd>{USAGE['total_tokens']}</dd>", detail)
                if valid:
                    self.assertEqual(self.preview().status_code, 200)
                else:
                    self.assertIn("来源不属于该条已选候选", detail)
                self.assertEqual(self.workflow.output.read_bytes(), original_page)
                self.assertEqual({file: file.read_bytes() for file in snapshots.rglob("*") if file.is_file()},
                                 original_snapshots)

    def test_final_analysis_write_failure_still_recovers_the_existing_artifact(self):
        self.enqueue()
        self.analyze.side_effect = analyze
        client_class = httpx.Client
        succeed = TaskRecords.succeed
        requests = []

        def respond(request):
            requests.append(request)
            return completion(fixture("reply.json"))

        def mock_client(**options):
            return client_class(transport=httpx.MockTransport(respond), **options)

        def fail_final_analysis(records, attempt, sha, summary, **options):
            if attempt["stage"] == "analyze":
                raise sqlite3.OperationalError("database is locked")
            return succeed(records, attempt, sha, summary, **options)

        with (patch.dict(os.environ, {"DEEPSEEK_MODEL": ""}),
              patch("ai_signal.analysis.httpx.Client", side_effect=mock_client), redirect_stdout(io.StringIO())):
            with patch.object(TaskRecords, "succeed", fail_final_analysis):
                with self.assertRaises(sqlite3.OperationalError):
                    self.workflow.process_next()
            running = self.get_status()
            self.assertEqual((running["status"], running["stage"]), ("running", "analyze"))
            self.open_app()
            self.assertTrue(self.workflow.process_next())

        ready = self.get_status()
        self.assertEqual(ready["status"], "ready_for_review")
        self.assertEqual(ready["latest"]["analyze"]["summary"]["usage"], USAGE)
        self.assertEqual(len(requests), 1)
        self.analyze.assert_called_once()

    def test_read_only_preview_and_bad_candidate_recovery(self):
        self.enqueue()
        self.assertTrue(self.workflow.process_next())
        task = self.workflow.get_task(LATEST)
        before = self.workflow.db_path.read_bytes()
        self.assertEqual(self.client.get(self.issue_url()).status_code, 200)
        self.assertEqual(self.client.get(self.issue_url("/status")).headers["Cache-Control"], "no-store")
        self.assertEqual(self.preview().headers["Cache-Control"], "no-store")
        self.assertEqual(self.workflow.db_path.read_bytes(), before)
        (Path(task["artifact_root"]) / task["active_artifacts"]["collect"]["artifact_path"]).write_bytes(b"bad")
        self.assertIn("草稿产物无法核对", self.preview().text)
        self.assertEqual(self.workflow.db_path.read_bytes(), before)
        self.assertEqual(self.post(self.issue_url("/regenerate"), version=1).status_code, 303)
        self.assertTrue(self.workflow.process_next())
        issue = self.get_status()
        self.assertEqual((issue["stage"], issue["error"]), ("collect", "artifact_invalid"))
        self.analyze.assert_called_once()
        self.collect.assert_called_once()
        self.assertEqual(self.post(self.issue_url("/retry"), attempts=len(issue["attempts"])).status_code, 303)
        self.assertTrue(self.workflow.process_next())
        self.assertEqual(self.get_status()["version"], 2)
        self.assertEqual(self.collect.call_count, 2)
        self.assertEqual(self.analyze.call_count, 2)

    def test_workbench_brand_assets_resolve_from_nested_pages(self):
        self.enqueue()
        self.assertTrue(self.workflow.process_next())
        for url in ("/", self.issue_url(), self.issue_url("/preview?version=1")):
            response = self.client.get(url)
            self.assertEqual(response.status_code, 200)
            self.assertIn("img-src 'self'", response.headers["Content-Security-Policy"])
            for filename in ("aisignal-workbench.png", "aisignal-icon.png", "favicon.ico"):
                self.assertRegex(response.text, rf'/assets/brand/{filename}\?v=[a-f0-9]{{12}}')
        favicon = self.client.get("/favicon.ico", follow_redirects=True)
        self.assertEqual(favicon.status_code, 200)
        self.assertEqual(favicon.data[:6], b"\x00\x00\x01\x00\x03\x00")
        favicon.close()

    def test_host_csrf_and_response_projection(self):
        def draft_with_markup(candidates, output, *, model=None, settings=None):
            reply = fixture("reply.json")
            reply["sections"]["github"]["items"][0]["title"] = "<b>需要转义的标题</b>"
            make_draft(candidates, output, reply)

        self.analyze.side_effect = draft_with_markup
        self.assertEqual(self.client.get("/", headers={"Host": "foreign.example"}).status_code, 400)
        self.assertEqual(self.client.post("/issues", data={"date": str(LATEST)}).status_code, 403)
        self.assertEqual(self.client.post("/issues", data={"date": str(LATEST), "csrf": "invalid"}).status_code, 403)
        self.assertIsNone(self.workflow.get_task(LATEST))
        self.enqueue()
        self.assertTrue(self.workflow.process_next())
        status = self.client.get(self.issue_url("/status"))
        preview = self.preview()
        self.assertIn("&lt;b&gt;需要转义的标题&lt;/b&gt;", preview.text)
        self.assertNotIn("<b>需要转义的标题</b>", preview.text)
        for hidden in ("artifact_root", "artifact_path", "sha256", "summary_json", self.root.name):
            self.assertNotIn(hidden, status.text)
            self.assertNotIn(hidden, preview.text)
        self.assertIn("frame-ancestors 'none'", preview.headers["Content-Security-Policy"])
        self.assertEqual(self.client.get(self.issue_url("/regenerate")).status_code, 405)

    def test_restart_recovers_queued_actions_and_incomplete_execution(self):
        self.assertEqual(self.post(date=str(LATEST), model="deepseek-v4-pro").status_code, 303)
        self.workflow.set_default_model("deepseek-flash")
        script = """
import os
import sys
from pathlib import Path
from unittest.mock import patch
from ai_signal.draft_workflow import DraftWorkflow

sys.path.insert(0, str(Path.cwd() / "tests"))
from test_publish import make_candidates, make_draft

def exit_during_analysis(candidates, output, *, model=None, settings=None):
    assert model == sys.argv[4], model
    if sys.argv[3] != "missing":
        make_draft(candidates, output, model=model)
    os._exit(23)

with patch("ai_signal.production.collect", side_effect=make_candidates), patch(
    "ai_signal.production.analyze", side_effect=exit_during_analysis
):
    DraftWorkflow(Path(sys.argv[1]), Path(sys.argv[2])).process_next()
"""
        cases = (
            ("missing", "interrupted", 0), ("saved", "ready_for_review", 1),
            ("regenerated", "ready_for_review", 2),
        )
        for mode, expected, version in cases:
            with self.subTest(mode=mode):
                if mode == "saved":
                    issue = self.get_status()
                    self.assertEqual(self.post(self.issue_url("/retry"), attempts=len(issue["attempts"])).status_code,
                                     303)
                if mode == "regenerated":
                    self.assertEqual(self.post(self.issue_url("/regenerate"), version=1).status_code, 303)
                self.assertEqual(self.get_status()["status"], "queued")
                expected_model = "deepseek-v4-pro" if mode == "missing" else "deepseek-flash"
                exited = subprocess.run([sys.executable, "-c", script, str(self.workflow.db_path),
                                         str(self.workflow.output), mode, expected_model],
                                        capture_output=True, text=True, timeout=20)
                self.assertEqual(exited.returncode, 23, exited.stderr)
                self.open_app()
                self.assertEqual(self.get_status()["status"], "running")
                with self.app.extensions["workbench_worker"]:
                    issue = self.wait_status(expected)
                self.assertIsNone(issue["pending"])
                self.assertEqual(issue["version"], version)
                self.assertFalse(self.workflow.process_next())
        self.collect.assert_not_called()
        self.analyze.assert_not_called()
