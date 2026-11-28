import json
import os
import sqlite3
import subprocess
import sys
import unittest
from contextlib import closing
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from zoneinfo import ZoneInfo

from ai_signal.__main__ import generate
from ai_signal.brief import Window


ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "tests" / "fixtures" / "brief.json"
EDITION_DATE = "2026-11-20"


class LocalBriefTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.db = self.root / "var" / "brief.sqlite3"
        self.output = self.root / "dist" / "index.html"

    def run_brief(self, fixture=FIXTURE, edition_date=EDITION_DATE):
        return subprocess.run(
            [sys.executable, "-m", "ai_signal", "--fixture", str(fixture),
             "--date", edition_date, "--db", str(self.db), "--output", str(self.output)],
            cwd=ROOT,
            capture_output=True,
            encoding="utf-8",
            env={**os.environ, "PYTHONIOENCODING": "utf-8"},
            timeout=30,
        )

    def assert_generated(self, fixture=FIXTURE):
        result = self.run_brief(fixture)
        self.assertEqual(result.returncode, 0, result.stderr)

    def query(self, sql):
        with closing(sqlite3.connect(self.db)) as db:
            return db.execute(sql).fetchall()

    def sample_data(self):
        return json.loads(FIXTURE.read_text(encoding="utf-8"))

    def write_fixture(self, data):
        path = self.root / "fixture.json"
        path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        return path

    def embedded_edition(self, page):
        payload = page.split("const edition = ", 1)[1].split(";\n", 1)[0]
        return json.loads(payload)

    def test_beijing_window_across_utc_and_year_boundaries(self):
        for local_date, utc_start, utc_end in (
            (date(2026, 11, 20), datetime(2026, 11, 19, tzinfo=UTC), datetime(2026, 11, 20, tzinfo=UTC)),
            (date(2027, 1, 1), datetime(2026, 12, 31, tzinfo=UTC), datetime(2027, 1, 1, tzinfo=UTC)),
        ):
            with self.subTest(local_date=local_date):
                window = Window.for_date(local_date)
                self.assertEqual((window.start, window.end), (utc_start, utc_end))
                self.assertEqual(window.end - window.start, timedelta(hours=24))
                self.assertEqual(
                    window.end.astimezone(ZoneInfo("Asia/Shanghai")),
                    datetime(local_date.year, local_date.month, local_date.day, 8, tzinfo=ZoneInfo("Asia/Shanghai")),
                )

    def test_cli_generates_page_and_stores_edition_items_and_sources(self):
        self.assert_generated()
        page = self.output.read_text(encoding="utf-8")
        for text in ("演示样例", "AISignal", "深入分析", "id=\"nav-mobile\"",
                     'class="brand-logo" src="data:image/png;base64,', 'href="data:image/x-icon;base64,'):
            self.assertIn(text, page)
        for size in (16, 32, 48):
            self.assertIn(f'rel="icon" type="image/png" sizes="{size}x{size}"', page)
        edition = self.embedded_edition(page)
        self.assertEqual(edition["date"], EDITION_DATE)
        self.assertEqual(edition["window_start"], "2026-11-19T08:00+08:00")
        self.assertEqual(edition["window_end"], "2026-11-20T08:00+08:00")
        fixture_items = self.sample_data()["items"]
        for stored, source in zip(edition["items"], fixture_items, strict=True):
            expected = {key: value for key, value in source.items() if key != "dedupe_key"}
            self.assertEqual({key: stored[key] for key in expected}, expected)
        items = edition["items"]
        self.assertEqual(sum(item["in_latest"] for item in items), 4)
        self.assertEqual(sum(item["section"] == "technology" for item in items), 2)
        self.assertEqual(sum(item["section"] == "politics" for item in items), 3)
        self.assertCountEqual(
            [item["github_group"] for item in items if item["section"] == "github"],
            ["ai", "ai", "system"],
        )
        self.assertTrue(all(item["analysis"] and item["limitations"] and item["background"] for item in items))

        self.assertEqual(
            self.query("SELECT edition_date, window_start_utc, window_end_utc, published_at_utc FROM editions"),
            [(EDITION_DATE, "2026-11-19T00:00:00Z", "2026-11-20T00:00:00Z", None)],
        )
        expected = [
            (EDITION_DATE, item["section"], item["title"], source["name"], source["url"])
            for item in fixture_items
            for source in item["sources"]
        ]
        self.assertEqual(
            self.query("""SELECT e.edition_date, i.section, i.title, s.name, s.url
                          FROM editions AS e JOIN items AS i ON i.edition_date = e.edition_date
                          JOIN item_sources AS s ON s.item_id = i.id ORDER BY i.id, s.id"""),
            expected,
        )
        self.assertEqual(self.query("PRAGMA foreign_key_check"), [])
        self.assertEqual(self.query("SELECT status, failure_stage, error FROM runs"), [("success", None, None)])

    def test_same_edition_rerun_reuses_stored_rows(self):
        self.assert_generated()
        original_page = self.output.read_bytes()
        original_editions = self.query("SELECT * FROM editions")
        original_items = self.query("SELECT * FROM items ORDER BY id")
        original_sources = self.query("SELECT * FROM item_sources ORDER BY id")

        self.assert_generated()

        self.assertEqual(self.output.read_bytes(), original_page)
        self.assertEqual(self.query("SELECT * FROM editions"), original_editions)
        self.assertEqual(self.query("SELECT * FROM items ORDER BY id"), original_items)
        self.assertEqual(self.query("SELECT * FROM item_sources ORDER BY id"), original_sources)
        self.assertEqual(self.query("SELECT status FROM runs ORDER BY run_id"), [("success",), ("success",)])

    def test_invalid_fixture_returns_error_and_preserves_page(self):
        self.assert_generated()
        original_page = self.output.read_bytes()

        missing_title = self.sample_data()
        del missing_title["items"][0]["title"]
        invalid_url = self.sample_data()
        invalid_url["items"][2]["sources"][0]["url"] = "file:///source.html"
        invalid_group = self.sample_data()
        invalid_group["items"][0]["github_group"] = "other"
        invalid_placement = self.sample_data()
        invalid_placement["items"][0]["in_latest"] = "false"
        cases = (
            (missing_title, EDITION_DATE, "items[0].title"),
            (invalid_url, "2026-11-21", "items[2].sources[0].url"),
            (invalid_group, EDITION_DATE, "items[0].github_group"),
            (invalid_placement, EDITION_DATE, "items[0].in_latest"),
        )
        for data, edition_date, message in cases:
            with self.subTest(message=message):
                result = self.run_brief(self.write_fixture(data), edition_date)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(message, result.stderr)
                self.assertEqual(self.output.read_bytes(), original_page)

        self.assertEqual(self.query("SELECT edition_date FROM editions"), [(EDITION_DATE,)])
        self.assertEqual(
            self.query("SELECT status, failure_stage FROM runs ORDER BY run_id"),
            [("success", None)] + [("failed", "fixture")] * len(cases),
        )

    def test_fixture_markup_is_rendered_as_text(self):
        data = self.sample_data()
        legacy_keys = {"1000001", "demo-coastal-flooding", "demo-air-sensors"}
        optional_fields = ("github_group", "in_latest", "limitations", "background")
        data["items"] = [item for item in data["items"] if item["dedupe_key"] in legacy_keys]
        for item in data["items"]:
            for field in optional_fields:
                item.pop(field, None)
        title = "Ruff </script><em>demo</em>"
        data["items"][0]["title"] = title
        fixture = self.write_fixture(data)
        self.assert_generated(fixture)
        original_page = self.output.read_bytes()
        with closing(sqlite3.connect(self.db)) as db, db:
            for field in optional_fields:
                db.execute(f"ALTER TABLE items DROP COLUMN {field}")
        self.assert_generated(fixture)
        self.assertEqual(self.output.read_bytes(), original_page)

        page = self.output.read_text(encoding="utf-8")
        self.assertEqual(self.embedded_edition(page)["items"][0]["title"], title)
        self.assertIn(r"Ruff \u003c/script\u003e\u003cem\u003edemo\u003c/em\u003e", page)
        self.assertNotIn(title, page)

    def test_local_output_swap_failure_preserves_page_and_cleans_temporary_file(self):
        self.assert_generated()
        original_page = self.output.read_bytes()

        with patch("ai_signal.file_output.os.replace", side_effect=PermissionError("示例替换失败")):
            with self.assertRaises(PermissionError):
                generate(FIXTURE, date.fromisoformat(EDITION_DATE), self.db, self.output)

        self.assertEqual(self.output.read_bytes(), original_page)
        self.assertEqual(list(self.output.parent.iterdir()), [self.output])
        self.assertEqual(self.query("SELECT status, failure_stage FROM runs ORDER BY run_id DESC LIMIT 1"),
                         [("failed", "output")])
