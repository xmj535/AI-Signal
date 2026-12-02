import io
import json
import os
import re
import shutil
import sqlite3
import stat
import sys
import unittest
from contextlib import closing, redirect_stderr, redirect_stdout
from copy import deepcopy
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from ai_signal.__main__ import main, publish_main, workbench_main
from ai_signal.analysis_data import assemble_brief, load_analysis_input
from ai_signal.publication_files import publication_lock, publication_paths, read_marker, verify_snapshot
from test_analysis import fixture


EARLIER = date(2026, 11, 19)
LATEST = date(2026, 11, 20)


def make_candidates(day, path, *, settings=None):
    data = fixture("candidates.json")
    repo = data["candidates"]["github"][0]
    identity = fixture_repository_id(day)
    repo.update(id=f"github:{identity}", repo_id=identity)
    original = json.dumps(data, ensure_ascii=False)
    dates = {"2026-11-19": str(day - timedelta(days=1)), "2026-11-20": str(day)}
    text = re.sub(r"2026-11-(?:19|20)", lambda match: dates[match[0]], original)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def fixture_repository_id(day):
    day = date.fromisoformat(str(day))
    return 11 if day == LATEST else 1000 + day.toordinal()


def make_draft(candidates, output, reply=None, *, model=None, settings=None):
    edition = load_analysis_input(candidates)
    reply = reply or fixture("reply.json")
    identity = f"github:{fixture_repository_id(edition.edition_date)}"
    if identity in edition.candidates["github"]:
        reply = json.loads(json.dumps(reply).replace('"github:11#', f'"{identity}#').replace('"github:11"', f'"{identity}"'))
    items, section_status = assemble_brief(reply, edition)
    output.write_text(json.dumps({
        **edition.edition_fields(), "items": items, "section_status": section_status,
        **({"model": model} if model is not None else {}),
    }, ensure_ascii=False), encoding="utf-8")


def selection_fixture():
    candidates = fixture("candidates.json")
    reply = fixture("reply.json")
    for section, size in (("github", 5), ("politics", 44), ("technology", 19)):
        template = candidates["candidates"][section][0]
        draft = reply["sections"][section]["items"][0]
        rows, picks = [], []
        for number in range(1, size + 1):
            identifier = f"{section}:{number}"
            candidate = deepcopy(template)
            title = f"{section} 样例 {number}"
            candidate.update(id=identifier, title=title)
            source = candidate["sources"][0]
            if section == "github":
                name = f"example-org/selection-{number}"
                candidate.update(repo_id=number, name=name, title=name)
                source["url"] = f"https://github.com/{name}"
            else:
                source.update(url=f"https://example.org/{section}/{number}", title=title)
            rows.append(candidate)
            if number <= 3:
                picks.append({**draft, "title": title, "candidate_ids": [identifier],
                              "source_ids": [identifier + "#1"]})
        candidates["candidates"][section] = rows
        reply["sections"][section]["items"] = picks
    candidates["collection_status"]["github"]["metadata"]["eligible_candidates"] = 5
    return candidates, reply


def make_archive_candidates(day, path, *, settings=None):
    make_candidates(day, path)
    data = json.loads(path.read_text(encoding="utf-8"))
    if day == EARLIER:
        data["candidates"]["technology"] = []
        data["collection_status"]["technology"]["status"] = "empty"
    for items in data["candidates"].values():
        for item in items:
            for source in item["sources"]:
                separator = "&" if "?" in source["url"] else "?"
                source["url"] += f"{separator}fixture_edition={day}"
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


def make_archive_draft(candidates, output, *, model=None, settings=None):
    day = load_analysis_input(candidates).edition_date
    reply = fixture("reply.json")
    if day == str(EARLIER):
        reply["sections"]["technology"]["items"] = []
    for section in reply["sections"].values():
        for item in section["items"]:
            item["title"] = f"{day} {item['title']}"
    make_draft(candidates, output, reply, model=model)


def page_payload(path):
    html = path.read_text(encoding="utf-8")
    return json.loads(html.split("const edition = ", 1)[1].split(";\n", 1)[0])


class PublishTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.private = self.root / "private"
        self.db = self.private / "ai_signal.sqlite3"
        self.output = self.root / "public" / "index.html"
        self.collect = self.start_patch("ai_signal.production.collect", side_effect=make_candidates)
        self.analyze = self.start_patch("ai_signal.production.analyze", side_effect=make_draft)

    def start_patch(self, name, **options):
        replacement = patch(name, **options)
        self.addCleanup(replacement.stop)
        return replacement.start()

    def invoke(self, day=LATEST, *, refresh_page=False):
        argv = ["ai_signal", "publish", "--date", str(day), "--db", str(self.db), "--output", str(self.output)]
        if refresh_page:
            argv.append("--refresh-page")
        stdout, stderr = io.StringIO(), io.StringIO()
        with patch.object(sys, "argv", argv), redirect_stdout(stdout), redirect_stderr(stderr):
            code = main()
        return code, stdout.getvalue(), stderr.getvalue()

    def succeeds(self, day=LATEST):
        code, _, error = self.invoke(day)
        self.assertEqual(code, 0, error)
        return read_marker(self.output)

    def fails(self, stage, day=LATEST, *, refresh_page=False):
        code, _, error = self.invoke(day, refresh_page=refresh_page)
        self.assertEqual(code, 1, error)
        self.assertIn(f"{stage} 阶段", error)
        self.assertEqual(self.query("SELECT status, failure_stage FROM runs ORDER BY run_id DESC LIMIT 1"),
                         [("failed", stage)])

    def query(self, sql):
        with closing(sqlite3.connect(self.db)) as db:
            return db.execute(sql).fetchall()

    def snapshot(self, day=LATEST):
        return self.private / "backups" / str(day)

    def test_cli_publishes_formal_page_and_rerun_and_older_date_preserve_it(self):
        marker = self.succeeds()
        original = self.output.read_bytes()
        text = original.decode("utf-8")
        self.assertEqual(marker.edition_date, str(LATEST))
        self.assertEqual(self.query("SELECT published_at_utc FROM editions"), [(marker.published_at,)])
        self.assertEqual(self.query("SELECT section, item_count FROM section_status ORDER BY section"),
                         [("github", 1), ("politics", 1), ("technology", 1)])
        self.assertEqual(self.query("SELECT COUNT(*) FROM items"), [(3,)])
        self.assertEqual(self.query("SELECT COUNT(*) FROM item_sources"), [(4,)])
        self.assertEqual(self.query("SELECT source_time_utc FROM item_sources ORDER BY id"), [
            (None,), ("2026-11-19T08:10:00Z",), ("2026-11-19T09:00:00Z",), ("2026-11-19T06:00:00Z",),
        ])
        self.assertIn("发布时间（北京时间）", text)
        self.assertNotIn("第 42 期 · 演示样例", text)
        self.assertNotIn("TensorRT-LLM MicroKernel", text)
        analysis = self.analyze.call_args.args[1]
        self.assertTrue(analysis.is_relative_to(self.private / "automatic" / self.db.name))
        self.assertTrue(analysis.is_file())
        self.assertEqual(list(self.output.parent.iterdir()), [self.output])
        self.assertEqual(verify_snapshot(self.snapshot()), marker)
        self.assertEqual(self.succeeds(), marker)
        self.fails("check", EARLIER)
        self.assertEqual(self.output.read_bytes(), original)
        self.assertEqual(self.query("SELECT COUNT(*) FROM editions"), [(1,)])
        self.collect.assert_called_once()
        self.analyze.assert_called_once()

    def test_cli_and_workbench_reject_public_root_overlapping_automatic_artifacts_before_writes(self):
        with patch("ai_signal.workbench.create_app", side_effect=AssertionError("startup must reject the path")):
            for relative in (".", "automatic", "automatic/brief.sqlite3/nested", "editions",
                             "public/../automatic"):
                with self.subTest(public_root=relative):
                    output = self.private / relative / "index.html"
                    args = ["--db", str(self.db), "--output", str(output)]
                    for command, options in ((publish_main, ["--date", str(LATEST)]), (workbench_main, [])):
                        stderr = io.StringIO()
                        with redirect_stderr(stderr):
                            self.assertEqual(command([*args, *options]), 1)
                        self.assertIn("必须", stderr.getvalue())
                        self.assertFalse(self.private.exists())
                        self.assertEqual(list(self.root.iterdir()), [])
        self.collect.assert_not_called()
        self.analyze.assert_not_called()

    def test_rejects_resolved_automatic_directory_alias(self):
        self.private.mkdir()
        public = self.output.parent
        public.mkdir()
        alias = self.private / "automatic"
        try:
            alias.symlink_to(public, target_is_directory=True)
        except OSError:
            self.skipTest("该账户无法创建符号链接")
        with self.assertRaisesRegex(ValueError, "公开目录必须与私有自动制作产物目录分开"):
            publication_paths(self.db, self.output)
        self.assertEqual(list(public.iterdir()), [])
        self.assertTrue(alias.is_symlink())

    @unittest.skipUnless(os.name == "posix", "POSIX publication permissions")
    def test_atomic_publication_grants_read_only_on_the_public_page(self):
        _, _, staging = publication_paths(self.db, self.output)
        replaced = []
        original = os.replace

        def observe_replace(source, target):
            if target == self.output:
                self.assertEqual(stat.S_IMODE(source.parent.stat().st_mode), 0o700)
                self.assertEqual(source.parent.parent, staging)
                self.assertEqual(stat.S_IMODE(source.stat().st_mode), 0o644)
                replaced.append(source.stat().st_ino)
            return original(source, target)

        umask = os.umask(0o077)
        try:
            with patch("ai_signal.file_output.os.replace", side_effect=observe_replace):
                for day in (EARLIER, LATEST):
                    self.assertEqual(self.succeeds(day).edition_date, str(day))
                    self.assertEqual(stat.S_IMODE(self.output.stat().st_mode), 0o644)
                    self.assertEqual(self.output.stat().st_ino, replaced[-1])
                    for backup in self.snapshot(day).iterdir():
                        self.assertEqual(stat.S_IMODE(backup.stat().st_mode), 0o600)
        finally:
            os.umask(umask)
        self.assertEqual(len(set(replaced)), 2)
        self.assertEqual(stat.S_IMODE(staging.stat().st_mode), 0o700)
        self.assertEqual([path.name for path in staging.iterdir()], [".index.html.publish.lock"])

    def test_failures_before_replacement_keep_previous_page_and_resume_prepared_edition(self):
        previous = self.succeeds(EARLIER)
        original = self.output.read_bytes()
        stages = {
            "collect": "production.collect", "analyze": "production.analyze",
            "validate": "production.read_publication_draft",
            "render": "publish.render_page", "replace": "publish.write_text_atomically",
        }
        for stage, target in stages.items():
            with self.subTest(stage=stage):
                with patch("ai_signal." + target, side_effect=OSError("模拟故障")):
                    self.fails(stage)
                self.assertEqual(self.output.read_bytes(), original)
                self.assertEqual(read_marker(self.output), previous)
                self.assertEqual(self.query(
                    "SELECT published_at_utc FROM editions WHERE edition_date = '2026-11-19'"
                ), [(previous.published_at,)])
        self.assertEqual(self.query(
            "SELECT published_at_utc FROM editions WHERE edition_date = '2026-11-20'"
        ), [(None,)])
        self.assertEqual(self.succeeds().edition_date, str(LATEST))
        self.assertEqual(self.collect.call_count, 2)
        self.assertEqual(self.analyze.call_count, 2)
        self.assertEqual(self.query("SELECT COUNT(*) FROM items"), [(6,)])

    def test_recovery_after_replacement_uses_timestamp_from_page(self):
        with patch("ai_signal.publish.mark_published", side_effect=sqlite3.OperationalError("模拟中断")):
            self.fails("mark_published")
        marker = read_marker(self.output)
        original = self.output.read_bytes()
        self.assertEqual(self.query("SELECT published_at_utc FROM editions"), [(None,)])
        self.assertFalse(self.snapshot().exists())
        self.assertEqual(self.succeeds(), marker)
        self.assertEqual(self.query("SELECT published_at_utc FROM editions"), [(marker.published_at,)])
        self.assertEqual(self.output.read_bytes(), original)
        self.assertEqual(verify_snapshot(self.snapshot()), marker)
        self.collect.assert_called_once()
        self.analyze.assert_called_once()

    def test_next_edition_recovers_previous_write_interruption_and_backs_up_both(self):
        with patch("ai_signal.publish.mark_published", side_effect=sqlite3.OperationalError("模拟中断")):
            self.fails("mark_published", EARLIER)
        previous = read_marker(self.output)
        original = self.output.read_bytes()
        self.assertEqual(self.query("SELECT published_at_utc FROM editions"), [(None,)])
        self.assertFalse(self.snapshot(EARLIER).exists())

        latest = self.succeeds(LATEST)

        self.assertEqual(verify_snapshot(self.snapshot(EARLIER)), previous)
        self.assertEqual((self.snapshot(EARLIER) / "index.html").read_bytes(), original)
        self.assertEqual(verify_snapshot(self.snapshot(LATEST)), latest)
        self.assertEqual(self.query("SELECT published_at_utc FROM editions ORDER BY edition_date"),
                         [(previous.published_at,), (latest.published_at,)])
        self.assertEqual(self.collect.call_count, 2)
        self.assertEqual(self.analyze.call_count, 2)

    def test_changed_source_link_fails_validation_and_keeps_previous_page(self):
        self.succeeds(EARLIER)
        original = self.output.read_bytes()

        def tampered_draft(candidates, output, *, model=None, settings=None):
            make_draft(candidates, output)
            data = json.loads(output.read_text(encoding="utf-8"))
            data["items"][0]["sources"][0]["url"] = "https://example.org/other"
            output.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")

        self.analyze.side_effect = tampered_draft
        self.fails("validate")
        self.assertEqual(self.output.read_bytes(), original)
        self.assertEqual(self.query("SELECT edition_date FROM editions"), [(str(EARLIER),)])

    def test_backup_failure_keeps_page_and_rerun_and_restore_succeed(self):
        with patch("ai_signal.publish.backup_published", side_effect=OSError("模拟备份失败")):
            self.fails("backup")
        marker = read_marker(self.output)
        self.assertEqual(self.query("SELECT published_at_utc FROM editions"), [(marker.published_at,)])
        self.assertFalse(self.snapshot().exists())
        self.assertEqual(self.succeeds(), marker)
        restored = self.root / "restored"
        shutil.copytree(self.snapshot(), restored)
        self.assertEqual(verify_snapshot(restored), marker)
        self.assertEqual((restored / "index.html").read_bytes(), self.output.read_bytes())
        self.collect.assert_called_once()
        self.analyze.assert_called_once()

    def test_next_edition_retries_previous_backup_before_replacing_homepage(self):
        with patch("ai_signal.publish.backup_published", side_effect=OSError("模拟备份失败")):
            self.fails("backup", EARLIER)
            previous = read_marker(self.output)
            original = self.output.read_bytes()
            self.assertFalse(self.snapshot(EARLIER).exists())

            self.fails("backup_previous", LATEST)

            self.assertEqual(self.output.read_bytes(), original)
            self.assertEqual(read_marker(self.output), previous)
            self.assertEqual(self.query("SELECT edition_date, published_at_utc FROM editions"),
                             [(str(EARLIER), previous.published_at)])
            self.assertFalse(self.snapshot(LATEST).exists())
            self.collect.assert_called_once()
            self.analyze.assert_called_once()

        latest = self.succeeds(LATEST)

        self.assertEqual(verify_snapshot(self.snapshot(EARLIER)), previous)
        self.assertEqual((self.snapshot(EARLIER) / "index.html").read_bytes(), original)
        self.assertEqual(verify_snapshot(self.snapshot(LATEST)), latest)

    def test_healthily_empty_sections_survive_publication(self):
        def collect_empty(day, path, *, settings=None):
            make_candidates(day, path)
            data = json.loads(path.read_text(encoding="utf-8"))
            data["candidates"]["technology"].clear()
            data["collection_status"]["technology"]["status"] = "empty"
            path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")

        def analyze_empty(candidates, output, *, model=None, settings=None):
            reply = fixture("reply.json")
            reply["sections"]["technology"]["items"].clear()
            reply["sections"]["politics"] = {"items": [], "empty_reason": "证据不足以确认事件。"}
            make_draft(candidates, output, reply, model=model)

        self.collect.side_effect = collect_empty
        self.analyze.side_effect = analyze_empty
        self.succeeds()
        self.assertEqual(self.query("SELECT section, status, reason, item_count FROM section_status ORDER BY section"), [
            ("github", "ok", None, 1),
            ("politics", "empty", "insufficient_evidence", 0),
            ("technology", "empty", "no_candidates", 0),
        ])
        self.assertEqual(self.query("SELECT COUNT(*) FROM items"), [(1,)])

    def test_same_output_is_locked_before_collection(self):
        lock = self.root / ".public-staging" / ".index.html.publish.lock"
        with publication_lock(lock):
            code, _, error = self.invoke()
        self.assertEqual(code, 1)
        self.assertIn("已有发布任务", error)
        self.collect.assert_not_called()
        self.analyze.assert_not_called()

    def test_keeps_seven_completed_snapshots(self):
        for days in range(7, -1, -1):
            self.succeeds(LATEST - timedelta(days=days))
        backups = self.private / "backups"
        self.assertEqual(len(list(backups.iterdir())), 7)
        self.assertFalse(self.snapshot(LATEST - timedelta(days=7)).exists())
        for snapshot in backups.iterdir():
            self.assertEqual(verify_snapshot(snapshot).edition_date, snapshot.name)

    def test_three_issues_embed_only_earlier_published_content_and_original_sources(self):
        self.collect.side_effect = make_archive_candidates
        self.analyze.side_effect = make_archive_draft
        published_days = (date(2026, 11, 17), EARLIER, LATEST)
        markers = {}
        for day in published_days:
            with patch("ai_signal.publish.datetime", wraps=datetime) as clock:
                clock.now.return_value = datetime(day.year, day.month, day.day, 1, tzinfo=UTC)
                markers[str(day)] = self.succeeds(day)
            if day == published_days[0]:
                with patch("ai_signal.publish.write_text_atomically", side_effect=OSError("模拟准备稿")):
                    self.fails("replace", date(2026, 11, 18))

        payload = page_payload(self.output)
        self.assertEqual(payload["date"], str(LATEST))
        self.assertEqual([issue["date"] for issue in payload["history"]], ["2026-11-19", "2026-11-17"])
        for issue in [payload, *payload["history"]]:
            with self.subTest(issue=issue["date"]):
                day = issue["date"]
                self.assertEqual(issue["published_at_local"], f"{day}T09:00:00+08:00")
                self.assertEqual(markers[day].published_at, f"{day}T01:00:00Z")
                self.assertEqual(issue["window_end"], f"{day}T08:00+08:00")
                self.assertTrue(all(item["title"].startswith(day) for item in issue["items"]))
                self.assertTrue(all(
                    f"fixture_edition={day}" in source["url"] for item in issue["items"] for source in item["sources"]
                ))
        self.assertEqual(payload["history"][0]["section_status"]["technology"]["reason"], "no_candidates")
        self.assertEqual({item["section"] for item in payload["history"][1]["items"]},
                         {"github", "politics", "technology"})
        first = self.snapshot(published_days[0]) / "index.html"
        second = self.snapshot(EARLIER) / "index.html"
        self.assertEqual(page_payload(first)["history"], [])
        self.assertEqual([issue["date"] for issue in page_payload(second)["history"]], ["2026-11-17"])

    def test_refresh_legacy_page_reads_sqlite_and_preserves_metadata_and_snapshot(self):
        self.succeeds(EARLIER)

        def old_render(edition, items, *, published_at, **kwargs):
            return f"""<html><head>
<meta name="ai-signal-edition" content="{edition['edition_date']}">
<meta name="ai-signal-published-at" content="{published_at}">
</head><body>Legacy home</body></html>"""

        with patch("ai_signal.publish.render_page", side_effect=old_render):
            marker = self.succeeds()
        original = self.output.read_bytes()
        original_rows = [self.query(f"SELECT * FROM {table}") for table in ("editions", "items", "item_sources")]
        self.collect.reset_mock()
        self.analyze.reset_mock()

        code, _, error = self.invoke(refresh_page=True)

        self.assertEqual(code, 0, error)
        self.assertNotEqual(self.output.read_bytes(), original)
        self.assertEqual(read_marker(self.output), marker)
        self.assertEqual([issue["date"] for issue in page_payload(self.output)["history"]], [str(EARLIER)])
        self.assertEqual([self.query(f"SELECT * FROM {table}") for table in ("editions", "items", "item_sources")],
                         original_rows)
        self.assertEqual((self.snapshot() / "index.html").read_bytes(), original)
        self.assertEqual(verify_snapshot(self.snapshot()), marker)
        self.collect.assert_not_called()
        self.analyze.assert_not_called()

    def test_refresh_failures_keep_original_page_and_never_collect(self):
        with patch("ai_signal.publish.backup_published", side_effect=OSError("模拟原始备份失败")):
            self.fails("backup")
        marker = read_marker(self.output)
        original = self.output.read_bytes()
        self.assertFalse(self.snapshot().exists())
        self.collect.reset_mock()
        self.analyze.reset_mock()
        for stage, target in (("backup", "backup_published"), ("render", "render_page"),
                              ("replace", "write_text_atomically")):
            with self.subTest(stage=stage):
                with patch("ai_signal.publish." + target, side_effect=OSError("模拟刷新失败")):
                    self.fails(stage, refresh_page=True)
                self.assertEqual(self.output.read_bytes(), original)
                self.assertEqual(read_marker(self.output), marker)
        self.assertEqual((self.snapshot() / "index.html").read_bytes(), original)
        self.assertEqual(verify_snapshot(self.snapshot()), marker)
        self.fails("check", EARLIER, refresh_page=True)
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("UPDATE editions SET published_at_utc = ?", ("2026-11-20T02:00:00Z",))
        self.fails("check", refresh_page=True)
        self.assertEqual(self.output.read_bytes(), original)
        self.collect.assert_not_called()
        self.analyze.assert_not_called()
