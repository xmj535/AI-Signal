import gzip
import io
import json
import tempfile
import unittest
from functools import partial
from collections import Counter
from contextlib import redirect_stderr, redirect_stdout
from datetime import date
from pathlib import Path
from subprocess import CompletedProcess
from unittest.mock import patch

import httpx

from ai_signal.__main__ import collect_main
from ai_signal.archive import RankedRepo, archive_hours, collect_archives, download_archive
from ai_signal.brief import Window
from ai_signal.collection_http import Budget, CollectionError, fetch
from ai_signal.collection_diagnostics import CollectionDiagnostics, observe_collection
from ai_signal.github_collection import collect_repositories
from ai_signal.news_collection import FeedSource, collect_news, merge_reports, parse_feed


COLLECTION_FIXTURES = Path(__file__).parent / "fixtures" / "collection"
EDITION_DATE = date(2026, 11, 20)
WINDOW = Window.for_date(EDITION_DATE)
RSS = (COLLECTION_FIXTURES / "world.rss").read_bytes()
ATOM = (COLLECTION_FIXTURES / "world.atom").read_bytes()
EMPTY_RSS = b'<rss version="2.0"><channel><title>Empty</title></channel></rss>'
OUTSIDE_RSS = b"""<rss version="2.0"><channel><title>Outside window</title>
  <item><title>Exclusive end</title><link>https://example.org/late</link>
    <pubDate>Fri, 20 Nov 2026 00:00:00 GMT</pubDate></item>
</channel></rss>"""
UNDATED_RSS = b"""<rss version="2.0"><channel><title>Unusable dates</title>
  <item><title>Missing date</title><link>https://example.org/no-date</link></item>
  <item><title>Invalid date</title><link>https://example.org/bad-date</link>
    <pubDate>not a date</pubDate></item>
</channel></rss>"""
RSS_SOURCE = FeedSource("politics", "RSS World", "https://world.example.org/feed")
ATOM_SOURCE = FeedSource("politics", "Atom World", "https://atom.example.org/feed")
TECH_SOURCE = FeedSource("technology", "Tech", "https://tech.example.org/feed")


def watch(event_id, repo_id, name, created_at="2026-11-19T00:00:00Z", action="started"):
    return {
        "id": event_id, "type": "WatchEvent", "created_at": created_at,
        "payload": {"action": action}, "repo": {"id": repo_id, "name": name},
    }


def archive_bytes(*events):
    lines = b"".join(json.dumps(event).encode() + b"\n" for event in events)
    return gzip.compress(lines, mtime=0)


def test_archive(url, path, timeout):
    hour = int(url.rsplit("-", 1)[1].split(".", 1)[0])
    first = watch("a", 11, "org/old")
    if hour == 0:
        events = [
            first, watch("before", 99, "org/outside", "2026-11-18T23:59:59Z"),
            watch("no-star", 99, "org/outside", action="stopped"),
            {"type": "PushEvent"},
            watch("c", 4, "org/four"),
            watch("d", 2, "org/two"),
        ]
    elif hour == 1:
        events = [first, watch("b", 11, "org/renamed", "2026-11-19T01:00:00Z")]
    elif hour == 23:
        events = [watch("end", 99, "org/outside", "2026-11-20T00:00:00Z")]
    else:
        events = [{"type": "PushEvent"}]
    path.write_bytes(archive_bytes(*events))


def response_repo(repo_id, name, description="An inference framework.", language="Python"):
    return httpx.Response(200, json={
        "id": repo_id, "full_name": name, "description": description, "language": language,
        "topics": ["inference", "ai", "ai"] if language else [],
        "html_url": f"https://github.com/{name}",
        "stargazers_count": 9000,
    })


class CollectionTests(unittest.TestCase):
    def test_curl_exit_code_takes_precedence_over_successful_http_headers(self):
        cases = ((28, "200", "archive_timeout"), (28, "000", "archive_timeout"),
                 (22, "404", "archive_missing"))
        for returncode, status, expected in cases:
            with self.subTest(returncode=returncode, status=status):
                result = CompletedProcess(["curl"], returncode, stdout=status, stderr="private diagnostic")
                with patch("ai_signal.archive.subprocess.run", return_value=result):
                    with self.assertRaises(CollectionError) as failed:
                        download_archive("https://data.gharchive.org/fixture.json.gz", Path("unused.gz"), 1)
                self.assertEqual(failed.exception.collection_code, expected)
                self.assertNotIn(result.stderr, str(failed.exception))

    def test_archive_diagnostics_capture_failed_hours_and_retry_success(self):
        attempts = Counter()
        secret = "http://private-token@proxy.example"

        def download(url, path, timeout):
            hour = int(url.split("-")[-1].split(".")[0])
            attempts[hour] += 1
            if attempts[hour] == 1:
                if hour == 0:
                    raise CollectionError(secret, code="archive_missing")
                if hour == 1:
                    raise CollectionError(secret, code="archive_timeout")
                if hour == 2:
                    path.write_bytes(b"broken gzip")
                    return
            path.write_bytes(archive_bytes({"type": "PushEvent"}))

        for retry in ((), (0,)):
            with self.subTest(retry=retry), tempfile.TemporaryDirectory() as directory:
                attempts.clear()
                logs = io.StringIO()
                events = []
                trace = CollectionDiagnostics()
                with redirect_stdout(logs), observe_collection(lambda data: events.append(json.dumps(data))):
                    with trace.step("archive", "archive_download"):
                        if retry:
                            collect_archives(WINDOW, Path(directory), Budget(10), download=download, retry_delays=retry)
                        else:
                            with self.assertRaises(CollectionError) as failed:
                                collect_archives(WINDOW, Path(directory), Budget(10), download=download, retry_delays=retry)
                            self.assertEqual(failed.exception.collection_code, "archive_missing")
                            self.assertNotIn(secret, str(failed.exception))
                stats = trace.summary["collection"]["archive"]
                self.assertEqual(stats["validated_hours"], 24 if retry else 21)
                self.assertEqual(stats["attempts"], 27 if retry else 24)
                hours = stats["recovered_hours"] if retry else stats["failed_hours"]
                self.assertEqual([hour["error"] for hour in hours], ["archive_missing", "archive_timeout", "archive_invalid"])
                self.assertEqual([hour["attempts"] for hour in hours], [2 if retry else 1] * 3)
                self.assertNotIn(secret, logs.getvalue() + "".join(events))

    def test_archive_diagnostics_distinguish_total_budget(self):
        trace = CollectionDiagnostics()
        with tempfile.TemporaryDirectory() as directory, self.assertRaises(CollectionError) as failed:
            with trace.step("archive", "archive_download"):
                collect_archives(WINDOW, Path(directory), Budget(0), download=test_archive)
        self.assertEqual(failed.exception.collection_code, "collection_budget")
        stats = trace.summary["collection"]["archive"]
        self.assertEqual((stats["status"], stats["validated_hours"], stats["attempts"]), ("failed", 0, 0))
        self.assertEqual(len(stats["failed_hours"]), 24)

    def test_archive_window_dedupe_repository_id_and_stable_ties(self):
        hours = archive_hours(WINDOW)
        self.assertEqual(len(hours), 24)
        self.assertEqual((hours[0], hours[-1]), ("2026-11-19-0", "2026-11-19-23"))
        with tempfile.TemporaryDirectory() as directory:
            results, status = collect_archives(
                WINDOW, Path(directory), Budget(10), download=test_archive, retry_delays=()
            )
        self.assertEqual(results, [
            RankedRepo(11, "org/renamed", 2), RankedRepo(2, "org/two", 1), RankedRepo(4, "org/four", 1),
        ])
        self.assertEqual(status["unique_star_events"], 4)
        self.assertEqual(status["validated_hours"], 24)

    def test_missing_corrupt_gzip_and_invalid_utf8_use_clean_retries(self):
        attempts = Counter()
        paths = {}

        def flaky_download(url, path, timeout):
            attempts[url] += 1
            paths.setdefault(url, set()).add(path)
            self.assertEqual(path.stat().st_size, 0)
            if attempts[url] == 1:
                if url.endswith("-0.json.gz"):
                    raise CollectionError("HTTP 404")
                ghost = watch("ghost", 98, "org/ghost")
                if url.endswith("-1.json.gz"):
                    path.write_bytes(gzip.compress(json.dumps(ghost).encode() + b"\n\xff\n"))
                    return
                if url.endswith("-23.json.gz"):
                    path.write_bytes(archive_bytes(ghost)[:-4])
                    return
            test_archive(url, path, timeout)

        with tempfile.TemporaryDirectory() as directory:
            ranked, status = collect_archives(WINDOW, Path(directory), Budget(10),
                                              download=flaky_download, retry_delays=(0,))
            self.assertEqual(list(Path(directory).iterdir()), [])
        self.assertEqual(status["attempts"], 27)
        self.assertEqual(status["unique_star_events"], 4)
        self.assertGreater(status["downloaded_bytes"], status["compressed_bytes"])
        self.assertNotIn(98, [repo.repo_id for repo in ranked])
        self.assertTrue(all(len(paths[url]) == count for url, count in attempts.items()))

    def test_malformed_watch_event_is_an_hour_failure(self):
        def download(url, path, timeout):
            path.write_bytes(archive_bytes(
                watch("missing-tz", 2, "org/two", "2026-11-19T03:00:00")
            ))

        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaisesRegex(CollectionError, "JSON 或事件字段无效"):
                collect_archives(WINDOW, Path(directory), Budget(10), download=download, retry_delays=())

    def test_metadata_identity_screening_and_replacement(self):
        replies = [
            httpx.Response(404),
            response_repo(2, "org/two", "Music playlist", None),
            response_repo(83, "org/mismatch"),
            response_repo(4, "org/four"),
            response_repo(5, "org/five"),
            response_repo(6, "org/six"),
        ]
        requests = []

        def respond(request):
            requests.append(request.url.path)
            return replies[len(requests) - 1]

        ranked = [RankedRepo(number, f"org/{number}", stars) for number, stars in
                  [(1, 10), (2, 9), (3, 8), (4, 7), (5, 6), (6, 6)]]
        with httpx.Client(transport=httpx.MockTransport(respond)) as client:
            candidates, status = collect_repositories(client, ranked, WINDOW, Budget(10), None)
        self.assertEqual(requests, [f"/repos/org/{number}" for number in range(1, 7)])
        self.assertEqual([item["id"] for item in candidates], ["github:4", "github:5", "github:6"])
        self.assertEqual(candidates[0]["stars_count"], 7)
        self.assertEqual(candidates[0]["topics"], ["ai", "inference"])
        self.assertEqual(candidates[0]["sources"][0]["url"], "https://github.com/org/four")
        self.assertEqual(candidates[0]["stars_source"]["window_end_utc"], "2026-11-20T00:00:00Z")
        self.assertEqual(status["lookup_outcomes"]["repo_id_mismatch"], 1)

    def test_rate_limit_within_budget_and_over_budget(self):
        replies = iter([httpx.Response(429, headers={"Retry-After": "6"}), response_repo(1, "org/one")])
        ranked = [RankedRepo(1, "org/one", 1)]
        budget = Budget(10)
        with httpx.Client(transport=httpx.MockTransport(lambda request: next(replies))) as client:
            with patch.object(budget, "wait", return_value=True) as wait:
                candidates, _ = collect_repositories(client, ranked, WINDOW, budget, None)
            wait.assert_called_once_with(6)
            self.assertEqual(len(candidates), 1)
        transport = httpx.MockTransport(lambda request: httpx.Response(403, headers={"Retry-After": "3600"}))
        with httpx.Client(transport=transport) as client:
            trace = CollectionDiagnostics()
            with self.assertRaisesRegex(CollectionError, "GitHub REST 限流"):
                with trace.step("github_rest", "github_unavailable"):
                    collect_repositories(client, ranked, WINDOW, Budget(10), None)
            progress = trace.summary["collection"]["github_rest"]
            self.assertEqual((progress["error"], progress["attempted"], progress["processed"]),
                             ("github_rate_limit", 1, 0))

    def test_rss_diagnostics_report_category_and_counts_without_urls(self):
        private = "private-proxy.example"
        source = FeedSource("politics", "Private feed fixture", f"https://{private}/feed")
        trace = CollectionDiagnostics()
        stdout = io.StringIO()
        with httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(503))) as client:
            with redirect_stdout(stdout), self.assertRaises(CollectionError):
                with trace.step("rss", "rss_unavailable"):
                    collect_news([source, TECH_SOURCE], WINDOW, Budget(10), fetcher=partial(fetch, client))
        progress = trace.summary["collection"]["rss"]
        self.assertEqual((progress["error"], progress["category"], progress["processed"], progress["failed"]),
                         ("rss_unavailable", "politics", 1, 1))
        self.assertNotIn(private, stdout.getvalue() + repr(progress))

    def test_metadata_outage_is_distinct_from_missing_all_repositories(self):
        ranked = [RankedRepo(1, "org/one", 1)]
        with httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(404))) as client:
            candidates, status = collect_repositories(client, ranked, WINDOW, Budget(10), None)
            self.assertEqual(candidates, [])
            self.assertEqual(status["status"], "empty")
        with httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(502))) as client:
            budget = Budget(10)
            with patch.object(budget, "wait", return_value=False):
                with self.assertRaisesRegex(CollectionError, "整体不可用"):
                    collect_repositories(client, ranked, WINDOW, budget, None)

    def test_rss_atom_dates_and_transitive_dedupe_keep_sources_and_parameters(self):
        rss_reports, rss_status = parse_feed(RSS, RSS_SOURCE, WINDOW)
        atom_reports, atom_status = parse_feed(ATOM, ATOM_SOURCE, WINDOW)
        self.assertEqual((rss_status["in_window"], rss_status["outside_window"], rss_status["skipped_time"]), (3, 2, 1))
        self.assertEqual((atom_status["in_window"], atom_status["skipped_time"]), (1, 1))
        self.assertEqual(rss_reports[0].time_utc, "2026-11-19T00:00:00Z")
        self.assertEqual(atom_reports[0].time_utc, "2026-11-19T07:00:00Z")
        candidates = merge_reports("politics", rss_reports + atom_reports)
        self.assertEqual(candidates, merge_reports("politics", list(reversed(rss_reports + atom_reports))))
        self.assertEqual([item["title"] for item in candidates], ["Different report", "shared report"])
        sources = candidates[1]["sources"]
        self.assertEqual([source["time_utc"] for source in sources], [
            "2026-11-19T07:00:00Z", "2026-11-19T01:00:00Z", "2026-11-19T00:00:00Z",
        ])
        self.assertIn("id=42&utm_source=rss", sources[2]["url"])
        self.assertEqual(sources[2]["summary"], "Report summary.")

    def test_updated_only_when_explicitly_configured(self):
        configured = FeedSource(ATOM_SOURCE.category, ATOM_SOURCE.name, ATOM_SOURCE.url, True)
        reports, status = parse_feed(ATOM, configured, WINDOW)
        self.assertEqual(status["in_window"], 2)
        self.assertEqual([(report.title, report.time_field) for report in reports],
                         [("shared report", "published"), ("Only updated", "updated")])
        self.assertEqual(reports[1].time_utc, "2026-11-19T07:30:00Z")

    def test_news_partial_failure_and_healthy_empty_section(self):
        replies = {RSS_SOURCE.url: httpx.Response(200, content=RSS),
                   ATOM_SOURCE.url: httpx.Response(503),
                   TECH_SOURCE.url: httpx.Response(200, content=EMPTY_RSS)}
        sources = [RSS_SOURCE, ATOM_SOURCE, TECH_SOURCE]
        for body, entries in ((EMPTY_RSS, 0), (OUTSIDE_RSS, 1)):
            with self.subTest(entries=entries):
                replies[TECH_SOURCE.url] = httpx.Response(200, content=body)
                with httpx.Client(transport=httpx.MockTransport(lambda request: replies[str(request.url)])) as client:
                    candidates, status = collect_news(sources, WINDOW, Budget(10), fetcher=partial(fetch, client))
                self.assertEqual(len(candidates["politics"]), 2)
                self.assertEqual(status["politics"]["failed_sources"], 1)
                self.assertEqual(status["technology"]["status"], "empty")
                self.assertEqual(status["technology"]["healthy_sources"], 1)
                self.assertEqual(candidates["technology"], [])
                source_status = status["technology"]["sources"][0]
                self.assertEqual(source_status["status"], "ok")
                self.assertEqual(source_status["entries"], entries)
                self.assertEqual(source_status["outside_window"], entries)
                self.assertEqual(source_status["skipped_time"], 0)
        replies[RSS_SOURCE.url] = httpx.Response(200, content=b"<rss version='2.0'><channel><item>")
        with httpx.Client(transport=httpx.MockTransport(lambda request: replies[str(request.url)])) as client:
            with self.assertRaisesRegex(CollectionError, "politics 整栏来源采集失败"):
                collect_news(sources, WINDOW, Budget(10), fetcher=partial(fetch, client))

    def test_news_source_with_no_usable_dates_is_failed(self):
        replies = {
            RSS_SOURCE.url: RSS, ATOM_SOURCE.url: UNDATED_RSS, TECH_SOURCE.url: EMPTY_RSS,
        }
        with httpx.Client(transport=httpx.MockTransport(
            lambda request: httpx.Response(200, content=replies[str(request.url)])
        )) as client:
            candidates, status = collect_news([RSS_SOURCE, ATOM_SOURCE, TECH_SOURCE], WINDOW, Budget(10), fetcher=partial(fetch, client))
        self.assertEqual(len(candidates["politics"]), 2)
        self.assertEqual(status["politics"]["healthy_sources"], 1)
        self.assertEqual(status["politics"]["failed_sources"], 1)
        failed = status["politics"]["sources"][1]
        self.assertEqual(failed["name"], ATOM_SOURCE.name)
        self.assertEqual(failed["status"], "failed")
        self.assertIn("2 个条目的时间均缺失或无法解析", failed["error"])

    def test_collect_cli_writes_stable_json_and_retains_it_on_archive_or_news_failure(self):
        def archive_runner(window, directory, budget):
            return collect_archives(window, directory, budget, download=test_archive, retry_delays=())

        def missing_archive(window, directory, budget):
            def download(url, path, timeout):
                if url.endswith("-23.json.gz"):
                    raise CollectionError("HTTP 404")
                test_archive(url, path, timeout)
            return collect_archives(window, directory, budget, download=download, retry_delays=(0,))

        backup = FeedSource("technology", "Backup Tech", "https://backup-tech.example.org/feed")
        tech_feed = ATOM

        def respond(request):
            if request.url.host == "api.github.com":
                number = {"renamed": 11, "two": 2, "four": 4}[request.url.path.split("/")[-1]]
                return response_repo(number, request.url.path.removeprefix("/repos/"))
            if str(request.url) in (TECH_SOURCE.url, backup.url):
                return httpx.Response(200, content=tech_feed)
            return httpx.Response(200, content=RSS)

        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "candidates.json"
            args = ["--date", str(EDITION_DATE), "--db", str(output.with_suffix(".sqlite3")), "--output", str(output)]
            stdout, stderr = io.StringIO(), io.StringIO()
            client_class = httpx.Client

            def client_factory(**options):
                return client_class(transport=httpx.MockTransport(respond), **options)

            def feed(url, budget, **options):
                with client_factory() as client:
                    return fetch(client, url, budget, **options)

            with (patch("ai_signal.runtime_settings.RuntimeSettings.collection",
                        return_value=([RSS_SOURCE, TECH_SOURCE, backup], None)),
                  patch("ai_signal.collection.fetch_feed", side_effect=feed),
                  patch("ai_signal.collection.shutil.which", return_value="test-curl"),
                  patch("ai_signal.collection.httpx.Client", side_effect=client_factory),
                  patch("ai_signal.collection.collect_archives", side_effect=archive_runner),
                  redirect_stdout(stdout), redirect_stderr(stderr)):
                self.assertEqual(collect_main(args), 0)
                saved = output.read_bytes()
                self.assertEqual(collect_main(args), 0)
                self.assertEqual(output.read_bytes(), saved)
                payload = json.loads(saved)
                self.assertEqual({key: len(rows) for key, rows in payload["candidates"].items()},
                                 {"github": 3, "politics": 2, "technology": 1})
                with patch("ai_signal.collection.collect_archives", side_effect=missing_archive):
                    self.assertEqual(collect_main(args), 1)
                    self.assertIn("2026-11-19-23 UTC", stderr.getvalue())
                    self.assertEqual(output.read_bytes(), saved)
                tech_feed = UNDATED_RSS
                self.assertEqual(collect_main(args), 1)
                failure = stderr.getvalue()
                self.assertIn("新闻 technology 整栏来源采集失败", failure)
                self.assertIn(f"{TECH_SOURCE.name}（订阅源中 2 个条目的时间均缺失或无法解析）", failure)
                self.assertIn(f"{backup.name}（订阅源中 2 个条目的时间均缺失或无法解析）", failure)
                self.assertEqual(output.read_bytes(), saved)
