import json
import os
import sqlite3
import subprocess
import sys
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from shutil import copyfile
from tempfile import TemporaryDirectory
from threading import Event
from unittest.mock import patch

import httpx

from ai_signal import collection_settings as news
from ai_signal.__main__ import analyze_main, collect_main
from ai_signal.collection_http import Budget, CollectionError
from ai_signal.credentials import CredentialStorageError
from ai_signal.draft_workflow import DraftWorkflow
from ai_signal.feed_http import fetch_feed, public_address
from ai_signal.runtime_settings import RuntimeSettings
from ai_signal.settings_probes import probe_credential, probe_feed
from test_analysis import completion, fixture_settings

try:
    from ai_signal.workbench import create_app
except ModuleNotFoundError as error:
    if error.name != "flask":
        raise
    create_app = None


class SettingsStorageTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(TemporaryDirectory())
        self.root = Path(directory)
        self.runtime = RuntimeSettings(self.root / "state.sqlite3")
        self.runtime.initialize()

    def database(self):
        db = sqlite3.connect(self.runtime.path)
        db.row_factory = sqlite3.Row
        return closing(db)

    def test_seed_snapshot_isolation_and_no_reseed(self):
        first, _ = self.runtime.collection()
        self.assertEqual(len(first), 6)
        with self.database() as db:
            row = news.rows(db)[0]
            news.change_source(db, row["id"], row["revision"], enabled=False)
        self.runtime.initialize()
        self.assertEqual(self.runtime.collection()[0], first[1:])
        store = self.runtime.credential("github")
        store.save(0, "fixture-github-token")
        other = RuntimeSettings(self.root / "other.sqlite3")
        other.initialize()
        self.assertEqual(other.collection()[1], None)
        clone = RuntimeSettings(self.root / "restore" / self.runtime.path.name)
        clone.path.parent.mkdir()
        copyfile(self.runtime.path, clone.path)
        self.assertEqual(len(clone.collection()[0]), 5)
        self.assertIsNone(clone.collection()[1])
        self.assertNotIn(b"fixture-github-token", clone.path.read_bytes())
        self.runtime.path.unlink()
        self.runtime.initialize()
        with self.assertRaises(CredentialStorageError):
            self.runtime.credential("github").read()

    def test_private_atomic_and_current_check_ordering(self):
        store = self.runtime.credential("deepseek")
        first = store.save(0, "fixture-private-key")
        previous = store.path.read_bytes()
        self.assertNotIn(b"fixture-private-key", previous)
        self.assertNotIn("fixture-private-key", repr(first))
        with patch("ai_signal.credentials.os.replace", side_effect=PermissionError):
            with self.assertRaises(CredentialStorageError):
                store.save(first.version, "fixture-next-key")
        self.assertEqual(store.path.read_bytes(), previous)
        one = store.begin_check(1, allow_anonymous=False)
        two = store.begin_check(1, allow_anonymous=False)
        with self.assertRaises(news.SettingsError):
            store.finish_check(1, one.active_check, "ok")
        current = store.finish_check(1, two.active_check, "auth")
        self.assertEqual((current.value, current.status), ("fixture-private-key", "auth"))
        self.assertEqual(store.clear(1).version, 2)
        with self.assertRaises(news.SettingsError):
            store.save(1, "fixture-obsolete")
        store.path.write_bytes(b"damaged")
        with self.assertRaises(CredentialStorageError):
            store.read()

    def test_collect_cli_uses_a_single_snapshot_then_reloads_configuration(self):
        store = self.runtime.credential("github")
        store.save(0, "fixture-original-token")
        previous, _ = self.runtime.collection()
        tokens, subscriptions = [], []
        archive_stats = {"validated_hours": 24, "expected_hours": 24,
                         "downloaded_bytes": 1024, "unique_star_events": 0}

        def archive(*_):
            if not tokens:
                store.save(1, "fixture-updated-token")
                with self.database() as db:
                    first = news.rows(db)[0]
                    news.change_source(db, first["id"], first["revision"], enabled=False)
            return [], archive_stats

        def github(_client, _ranked, _window, _budget, token, *, history):
            from ai_signal.github_collection import collect_repositories

            tokens.append(token)
            return collect_repositories(_client, _ranked, _window, _budget, token, history=history)

        def rss(sources, *_args, **_kwargs):
            subscriptions.append(sources)
            return {"politics": [], "technology": []}, {}

        output = self.root / "candidates.json"
        args = ["--date", str(date(2026, 11, 20)), "--db", str(self.runtime.path), "--output", str(output)]
        with (patch.dict(os.environ, {"GITHUB_TOKEN": "ignored-github-fixture"}),
              patch("ai_signal.collection.shutil.which", return_value="curl"),
              patch("ai_signal.collection.collect_archives", side_effect=archive),
              patch("ai_signal.collection.collect_repositories", side_effect=github),
              patch("ai_signal.collection.collect_news", side_effect=rss)):
            self.assertEqual(collect_main(args), 0)
            self.assertEqual(collect_main(args), 0)
        self.assertEqual(tokens, ["fixture-original-token", "fixture-updated-token"])
        self.assertEqual(subscriptions, [previous, previous[1:]])
        for token in tokens:
            self.assertNotIn(token.encode(), output.read_bytes())

    def test_two_processes_cannot_remove_last_active_source(self):
        with self.database() as db:
            one, two, three = [row for row in news.rows(db) if row["category"] == "politics"]
            news.change_source(db, three["id"], 1, enabled=False)
        command = """from ai_signal.collection_settings import change_source, SettingsError
import sqlite3, sys
db=sqlite3.connect(sys.argv[1])
db.row_factory=sqlite3.Row
try:
    change_source(db,int(sys.argv[2]),1,enabled=False)
except SettingsError as error:
    sys.exit(5 if error.code=='last_enabled' else 9)
"""
        processes = [subprocess.Popen([sys.executable, "-c", command, str(self.runtime.path), str(row["id"])])
                     for row in (one, two)]
        self.assertEqual(sorted(proc.wait(timeout=10) for proc in processes), [0, 5])
        self.assertEqual(sum(source.category == "politics" for source in self.runtime.collection()[0]), 1)


class ProbeTests(unittest.TestCase):
    def test_rss_parsing_and_redirect_constraints(self):
        empty = b'<rss version="2.0"><channel><title>Fixture</title></channel></rss>'
        with patch("ai_signal.settings_probes.fetch_feed", return_value=(200, {}, empty)):
            self.assertEqual(probe_feed("https://example.org/feed"), "empty")
        with patch("ai_signal.settings_probes.fetch_feed", return_value=(200, {}, b"<html>error</html>")):
            self.assertEqual(probe_feed("https://example.org/feed"), "format")
        self.assertTrue(public_address("1.1.1.1"))
        for address in ("127.0.0.1", "10.0.0.1", "100.64.0.1", "169.254.169.254", "::1", "::ffff:10.0.0.1",
                        "64:ff9b::a00:1", "224.1.2.3", "fe80::1"):
            self.assertFalse(public_address(address), address)
        with (patch("ai_signal.feed_http._hop", return_value=(302, "file:///local", b"")) as hop,
              self.assertRaises(CollectionError)):
            fetch_feed("https://example.org/feed", Budget(3), max_bytes=512)
        hop.assert_called_once()

    def test_provider_contract_and_no_redirect(self):
        client = httpx.Client
        requests = []

        def respond(request):
            requests.append(request)
            if request.url.path == "/user":
                return httpx.Response(200, json={"login": "fixture"})
            if request.url.path == "/models":
                return httpx.Response(200, json={"data": [{"id": "fixture-model"}]})
            return httpx.Response(302, headers={"Location": "https://example.org/redirect"})

        with patch("ai_signal.settings_probes.httpx.Client", side_effect=lambda **kwargs:
                   client(transport=httpx.MockTransport(respond), **kwargs)):
            self.assertEqual(probe_credential("github", "fixture"), "ok")
            self.assertEqual(probe_credential("deepseek", "fixture"), "ok")
            self.assertEqual(probe_credential("github", None), "unavailable")
        self.assertEqual([request.url.host for request in requests], ["api.github.com", "api.deepseek.com", "api.github.com"])
        self.assertEqual([request.headers.get("Authorization") for request in requests],
                         ["Bearer fixture", "Bearer fixture", None])


@unittest.skipUnless(create_app, "需要 workbench 可选依赖")
class SettingsRouteTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.workflow = DraftWorkflow(root / "state.sqlite3", root / "public" / "index.html")
        self.app = create_app(self.workflow)
        self.app.testing = True
        self.client = self.app.test_client()
        self.runtime = RuntimeSettings(self.workflow.db_path)
        self.probe = self.enterContext(patch("ai_signal.workbench_settings.probe_credential", return_value="ok"))
        self.feed = self.enterContext(patch("ai_signal.workbench_settings.probe_feed", return_value="empty"))
        self.github = "/settings/collection/github/"
        self.deepseek = "/settings/deepseek/credential/"

    def post(self, endpoint, client=None, **form):
        client = client or self.client
        client.get("/settings/collection")
        with client.session_transaction() as state:
            csrf = state["csrf"]
        return client.post(endpoint, data={**form, "csrf": csrf}, headers={"Accept": "application/json"})

    def test_proof_binding_clear_and_model_independence(self):
        key = "fixture-sentinel-key"
        candidate = {"secret": key, "version": 0, "mode": "candidate"}
        self.assertEqual(self.client.post(self.github + "save", data=candidate).status_code, 403)
        attempt = self.post(self.github + "test", **candidate)
        self.assertEqual(attempt.json["outcome"], "ok")
        self.assertNotIn(key, attempt.text)
        proof = attempt.json["proof"]
        other = self.app.test_client()
        for result in (
            self.post(self.deepseek + "save", **candidate, proof=proof),
            self.post(self.github + "save", client=other, **candidate, proof=proof),
            self.post(self.github + "save", **{**candidate, "secret": "changed"}, proof=proof),
        ):
            self.assertEqual(result.status_code, 422)
        with patch("ai_signal.workbench_settings.CHECK_LIFETIME", -1):
            self.assertEqual(self.post(self.github + "save", **candidate, proof=proof).status_code, 422)
        self.assertEqual(self.post(self.github + "save", **candidate, proof=proof).status_code, 200)
        self.assertEqual(self.post(self.github + "save", **candidate, proof=proof).status_code, 409)
        self.probe.return_value = "rate_limit"
        self.assertNotIn("proof", self.post(self.github + "test", **{**candidate, "version": 1}).json)
        self.assertEqual(self.post(self.github + "test", version=1, mode="current").json["state"]["status"], "rate_limit")
        self.assertEqual(self.runtime.collection()[1], key)
        self.assertNotIn(key, self.client.get("/settings/collection").text)
        self.assertNotIn(key.encode(), self.workflow.db_path.read_bytes())
        with patch.dict(os.environ, {"GITHUB_TOKEN": "ignore-this", "DEEPSEEK_API_KEY": "ignore-this"}):
            self.assertEqual(self.post(self.github + "clear", version=1).status_code, 200)
            self.assertIsNone(self.runtime.collection()[1])
            self.assertIsNone(self.runtime.credential("deepseek").read().value)
        self.assertEqual(self.post("/settings/deepseek", model="deepseek-v4-pro").status_code, 303)
        self.probe.return_value = "ok"
        proof = self.post(self.deepseek + "test", **candidate).json["proof"]
        self.assertEqual(self.post(self.deepseek + "save", **candidate, proof=proof).status_code, 200)
        self.assertIn('id="effective-model">deepseek-v4-pro', self.client.get("/settings/deepseek").text)
        self.assertEqual(self.post(self.deepseek + "clear", version=1).status_code, 200)
        self.assertIn('id="effective-model">deepseek-v4-pro', self.client.get("/settings/deepseek").text)

    def test_source_validation_edit_and_stale_actions(self):
        base = "/settings/collection/sources"
        values = {"category": "politics", "name": "  Example Feed  ", "url": "https://example.org/?Opt=ABC&x=Y"}
        self.feed.return_value = "unavailable"
        self.assertEqual(self.post(base + "/test", **values).json["outcome"], "unavailable")
        failed = self.post(base, **values)
        self.assertEqual((failed.status_code, failed.json["code"]), (422, "unavailable"))
        self.feed.return_value = "empty"
        self.assertEqual(self.post(base + "/test", **values).json["outcome"], "empty")
        created = self.post(base, **values).json["source_id"]
        self.assertGreater(created, 6)
        duplicate = {**values, "url": "https://EXAMPLE.org:443/?Opt=ABC&x=Y"}
        self.assertEqual(self.post(base, **duplicate).json["code"], "duplicate")
        self.assertEqual(self.post(base, **{**duplicate, "category": "technology"}).status_code, 200)
        route = f"{base}/{created}"
        self.assertEqual(self.post(route + "/toggle", enabled=0, revision=1).status_code, 200)
        self.assertEqual(self.post(route + "/remove", revision=1).status_code, 409)
        self.assertEqual(self.post(route + "/test", revision=2).status_code, 200)
        edited = self.post(route + "/edit", **{**values, "revision": 2, "url": "https://example.org/replaced"})
        self.assertEqual(edited.status_code, 200)
        with self.workflow.read_database() as db:
            row = news.source_at(db, created, 3)
            self.assertEqual((row["name"], row["last_check_status"], row["enabled"]), ("Example Feed", None, 0))
        self.assertEqual(self.post(route + "/remove", revision=3).status_code, 200)

    def test_schedule_write_finishes_while_collection_response_is_paused(self):
        from flask import render_template

        collection_url = "/settings/collection"
        sources_url = collection_url + "/sources"
        values = {"category": "politics", "name": "Fixture Before Edit", "url": "https://example.org/fixture.xml"}
        source_id = self.post(sources_url, **values).json["source_id"]
        source_url = f"{sources_url}/{source_id}"
        schedule = self.app.extensions["scheduled_publication"]
        with self.client.session_transaction() as state:
            csrf = state["csrf"]

        write_database = schedule.workflow._write_database
        read_credential = RuntimeSettings.credential
        now = datetime(2026, 11, 20, 0, 0, tzinfo=UTC)
        schedule.clock = lambda: now
        schedule.save_schedule(True, "08:15")

        @contextmanager
        def fail_fast_writer():
            with write_database() as db:
                # A leaked read lock must fail the write, regardless of machine speed.
                db.execute("PRAGMA busy_timeout=0")
                yield db

        def edit():
            return self.client.post(source_url + "/edit", headers={"Accept": "application/json"},
                                    data={**values, "name": "Fixture After Edit", "revision": 1, "csrf": csrf})

        def remove():
            return self.client.post(source_url + "/remove", headers={"Accept": "application/json"},
                                    data={"revision": 2, "csrf": csrf})

        for offset, (stage, request) in enumerate((
            ("credential", lambda: self.client.get(collection_url)),
            ("collection_settings.html", lambda: self.client.get(collection_url)),
            ("config_sources.html", edit),
            ("config_sources.html", remove),
        )):
            now = datetime(2026, 11, 20, 0, 16, tzinfo=UTC) + timedelta(days=offset)
            with self.subTest(stage=stage, date=now.date()):
                reached, release = Event(), Event()

                def pause():
                    reached.set()
                    self.assertTrue(release.wait(10), "未释放采集设置请求")

                def credential(runtime, service):
                    if stage == "credential" and service == "github":
                        pause()
                    return read_credential(runtime, service)

                def render(template, **context):
                    if template == stage:
                        pause()
                    return render_template(template, **context)

                with (patch.object(schedule.workflow, "_write_database", fail_fast_writer),
                      patch.object(RuntimeSettings, "credential", credential),
                      patch("ai_signal.workbench_settings.render_template", side_effect=render),
                      ThreadPoolExecutor(max_workers=2) as pool):
                    collection = pool.submit(request)
                    try:
                        self.assertTrue(reached.wait(5), "采集设置请求未到达暂停点")
                        write = pool.submit(schedule.poll)
                        trigger = write.result(timeout=5)
                        self.assertIsNotNone(trigger)
                        self.assertEqual((trigger.edition_date, trigger.status), (now.date().isoformat(), "waiting"))
                        self.assertFalse(collection.done())
                    finally:
                        release.set()
                    response = collection.result(timeout=5)

                self.assertEqual(schedule.history()[0], trigger)
                self.assertEqual(response.status_code, 200)
                if request is edit:
                    self.assertEqual(response.json["source_id"], source_id)
                    self.assertIn("Fixture After Edit", response.json["html"])
                    self.assertNotIn("Fixture Before Edit", response.json["html"])
                elif request is remove:
                    self.assertEqual(response.json["source_id"], source_id)
                    self.assertNotIn(f'data-source-id="{source_id}"', response.json["html"])
                else:
                    self.assertIn("Fixture Before Edit", response.text)
                    self.assertIn("匿名访问", response.text)

    def test_source_name_rules_and_saved_configuration_survive_collection_and_analysis(self):
        base = "/settings/collection/sources"
        values = {"category": "politics", "name": "  Fixture Feed  ", "url": "https://example.org/fixture.xml"}
        created = self.post(base, **values).json["source_id"]
        route = f"{base}/{created}/edit"
        duplicate = {**values, "url": "https://example.org/other.xml"}
        self.assertEqual(self.post(base, **duplicate).json["code"], "duplicate_name")
        self.assertEqual(self.post(base, **{**duplicate, "name": "bad\x00name"}).json["code"], "source_name")
        self.assertEqual(self.post(base + "/test", **duplicate).json["code"], "duplicate_name")
        self.feed.assert_not_called()
        self.assertEqual(self.post(route, **{**values, "name": "NPR World"}, revision=1).json["code"], "duplicate_name")
        self.assertEqual(self.post(route, **{**values, "name": "Fixture Renamed"}, revision=1).status_code, 200)
        self.assertEqual(self.post(route, **{**values, "category": "technology", "name": "NASA"},
                                   revision=2).json["code"], "duplicate_name")
        accepted = {**values, "category": "technology", "name": "Fixture Renamed"}
        self.assertEqual(self.post(route, **accepted, revision=2).status_code, 200)
        self.assertEqual(self.post(base, **{**duplicate, "name": "Fixture Renamed"}).status_code, 200)

        fixture_settings(self.workflow.db_path)
        candidates = self.workflow.db_path.with_name("candidates.json")
        output = candidates.with_name("analysis.json")
        db_flags = ["--db", str(self.workflow.db_path)]
        article = b"""<item><title>Fixture article</title><link>https://example.org/article</link>
          <pubDate>Thu, 19 Nov 2026 12:00:00 GMT</pubDate></item>"""

        def rss(url, *_args, **_kwargs):
            item = article if url == values["url"] else b""
            return 200, {}, b'<rss version="2.0"><channel><title>Fixture</title>' + item + b'</channel></rss>'

        archive = {"validated_hours": 24, "expected_hours": 24, "downloaded_bytes": 1, "unique_star_events": 0}
        with (patch("ai_signal.collection.shutil.which", return_value="fixture-curl"),
              patch("ai_signal.collection.collect_archives", return_value=([], archive)),
              patch("ai_signal.collection.fetch_feed", side_effect=rss)):
            self.assertEqual(collect_main([*db_flags, "--date", "2026-11-20", "--output", str(candidates)]), 0)
        material = json.loads(candidates.read_text(encoding="utf-8"))
        item, = material["candidates"]["technology"]
        self.assertEqual(item["sources"][0]["name"], "Fixture Renamed")
        reply = {"sections": {
            "github": {"items": [], "empty_reason": None},
            "politics": {"items": [], "empty_reason": None},
            "technology": {"items": [{"title": "资讯样例", "fact": "已读取来源。",
                                      "analysis": "栏目移动后的引用仍可验证。",
                                      "candidate_ids": [item["id"]], "source_ids": [item["id"] + "#1"]}]},
        }}
        with patch("ai_signal.analysis.request_completion", return_value=completion(reply).json()):
            self.assertEqual(analyze_main([*db_flags, "--input", str(candidates), "--output", str(output)]), 0)
        arranged, = json.loads(output.read_text(encoding="utf-8"))["items"]
        self.assertEqual((arranged["section"], arranged["sources"][0]["name"]), ("technology", "Fixture Renamed"))

    def test_later_failed_probe_revokes_preceding_proof_for_the_same_candidate(self):
        for service, endpoint in (("github", self.github), ("deepseek", self.deepseek)):
            with self.subTest(service=service):
                store = self.runtime.credential(service)
                saved = store.save(0, "fixture-current")
                candidate = {"secret": "fixture-next-key", "version": saved.version, "mode": "candidate"}
                self.probe.return_value = "ok"
                proof = self.post(endpoint + "test", **candidate).json["proof"]
                self.probe.return_value = "auth"
                failed = self.post(endpoint + "test", client=self.app.test_client(), **candidate)
                self.assertEqual(failed.json["outcome"], "auth")
                self.assertNotIn("proof", failed.json)
                self.assertEqual(self.post(endpoint + "save", **candidate, proof=proof).json["code"], "proof")
                self.assertEqual(store.read(), saved)
                self.probe.return_value = "ok"
                newer = self.post(endpoint + "test", **candidate).json["proof"]
                self.assertNotEqual(proof, newer)
                self.assertEqual(self.post(endpoint + "save", **candidate, proof=proof).status_code, 422)
                self.assertEqual(self.post(endpoint + "save", **candidate, proof=newer).status_code, 200)

    def test_concurrent_probes_follow_start_order_and_keep_current_secret(self):
        for service, endpoint, outcome in (("github", self.github, "auth"), ("deepseek", self.deepseek, "ok")):
            with self.subTest(service=service):
                store = self.runtime.credential(service)
                saved = store.save(0, "fixture-current")
                candidate = {"secret": "fixture-next-key", "version": saved.version, "mode": "candidate"}
                previous = self.post(endpoint + "test", **candidate).json["proof"]
                started, release = Event(), Event()

                def slow_probe(_service, _value):
                    started.set()
                    self.assertTrue(release.wait(10))
                    return "ok"

                replies = iter((slow_probe, lambda *_: outcome))
                self.probe.side_effect = lambda *args: next(replies)(*args)
                with ThreadPoolExecutor() as executor:
                    older = executor.submit(self.post, endpoint + "test", client=self.app.test_client(), **candidate)
                    try:
                        self.assertTrue(started.wait(10))
                        self.assertEqual(self.post(endpoint + "save", **candidate, proof=previous).status_code, 422)
                        newer = self.post(endpoint + "test", **candidate)
                        self.assertEqual(newer.json["outcome"], outcome)
                    finally:
                        release.set()
                    self.assertEqual(older.result(timeout=10).status_code, 409)
                self.probe.side_effect = None
                self.assertEqual(self.post(endpoint + "save", **candidate, proof=previous).status_code, 422)
                self.assertEqual(store.read(), saved)
                if outcome == "ok":
                    self.assertEqual(self.post(endpoint + "save", **candidate,
                                               proof=newer.json["proof"]).status_code, 200)
