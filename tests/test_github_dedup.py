import json
import re
import sqlite3
import unittest
from contextlib import closing, contextmanager
from datetime import date
from pathlib import Path
from shutil import copyfile
from tempfile import TemporaryDirectory
from unittest.mock import patch

import httpx

from ai_signal.__main__ import collect_main
from ai_signal.archive import RankedRepo
from ai_signal.brief import Item, Source, Window
from ai_signal.collection_http import Budget, CollectionError
from ai_signal.draft_workflow import ActionConflict, DraftWorkflow
from ai_signal.github_collection import collect_repositories
from ai_signal.github_history import CONFLICT, RecentGitHub
from ai_signal.issue_deletion import deletion_state
from ai_signal.publish import PublicationFailure, publication_error_code, publish
from ai_signal.publication_files import verify_snapshot
from ai_signal.runtime_settings import RuntimeSettings
from ai_signal.scheduled_execution import ScheduledExecution
from ai_signal.storage import initialize, mark_published, read_edition, remove_unpublished_issue, save_edition
from test_analysis import fixture
from test_collection import response_repo
from test_publish import fixture_repository_id, make_candidates, make_draft
from test_scheduled_publication import beijing
from test_workbench import create_app


DAY = date(2026, 12, 2)
PREVIOUS = date(2026, 12, 1)
RANKED = [RankedRepo(number, f"example-org/project-{number}", 100 - number) for number in range(1, 32)]


def project(key, url):
    return Item("github", key, "Fixture repository", "Fact", "Analysis", None, None, 1,
                [Source("GitHub", url, url)])


def seed_edition(db, day, items, *, published=True):
    day = date.fromisoformat(str(day))
    save_edition(db, str(day), Window.for_date(day), items)
    if published:
        mark_published(db, str(day), f"{day}T01:00:00Z")


def repo_fixture(day, path, *, settings=None, number=None):
    make_candidates(day, path)
    if number is not None:
        payload = json.loads(path.read_bytes())
        payload["candidates"]["github"][0].update(id=f"github:{number}", repo_id=number)
        path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")


def model_fixture(candidates, output, **options):
    payload = json.loads(candidates.read_bytes())
    reply = fixture("reply.json")
    rows = payload["candidates"]["github"]
    template = reply["sections"]["github"]["items"][0]
    reply["sections"]["github"]["items"] = [
        {**template, "title": f"样例项目 {row['repo_id']}", "candidate_ids": [row["id"]],
         "source_ids": [row["id"] + "#1"]} for row in rows
    ]
    make_draft(candidates, output, reply, **options)


@contextmanager
def offline_collection(ranked):
    template = fixture("candidates.json")
    sections = ("politics", "technology")
    archive = {**template["collection_status"]["github"]["archive"], "downloaded_bytes": 512}
    client_type = httpx.Client
    projects = {f"/repos/{repo.repo_name}": repo for repo in ranked}
    requests = []

    def respond(request):
        requests.append(request.url.path)
        repo = projects[request.url.path]
        return response_repo(repo.repo_id, repo.repo_name)

    def client(**options):
        return client_type(transport=httpx.MockTransport(respond), **options)

    def news(_sources, window, *_args, **_options):
        end = window.end.date()
        payload = json.loads(json.dumps(template).replace("2026-11-20", "END")
                             .replace("2026-11-19", str(window.start.date())).replace("END", str(end)))
        return ({section: payload["candidates"][section] for section in sections},
                {section: payload["collection_status"][section] for section in sections})

    with (patch("ai_signal.collection.shutil.which", return_value="fixture-curl"),
          patch("ai_signal.collection.collect_archives", return_value=(ranked, archive)),
          patch("ai_signal.collection.collect_news", side_effect=news),
          patch("ai_signal.collection.httpx.Client", side_effect=client)):
        yield requests


class GitHubDedupTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.db = self.root / "site.sqlite3"
        self.output = self.root / "public" / "index.html"
        self.workflow = DraftWorkflow(self.db, self.output)
        self.workflow.initialize_storage()

    def test_december_2_five_anonymized_projects_all_excluded(self):
        # Reproduce the documented overlap pattern with surrogate repository identities.
        with closing(sqlite3.connect(self.db)) as db:
            initialize(db)
            seed_edition(db, "2026-11-28", [project("github:6", "https://github.com/example-org/outside")])
            seed_edition(db, "2026-11-30", [project(f"github:{n}", f"https://github.com/old/project-{n}")
                                           for n in (1, 2, 3)])
            seed_edition(db, "2026-12-01", [project(f"github:{n}", f"https://github.com/old/project-{n}")
                                           for n in (3, 4, 5)])
            seed_edition(db, "2026-12-02", [project("github:6", "https://github.com/example-org/today")])
            seed_edition(db, "2026-12-03", [project("github:7", "https://github.com/example-org/future")])
        history = RuntimeSettings(self.db).github_history(str(DAY))
        self.assertEqual(history.editions, ("2026-11-30", "2026-12-01"))
        with httpx.Client(transport=httpx.MockTransport(lambda _: self.fail("unexpected REST request"))) as client:
            rows, status = collect_repositories(client, RANKED[:5], Window.for_date(DAY), Budget(), None, history=history)
        self.assertEqual(rows, [])
        self.assertEqual(status["dedup"], {
            "version": 1, "editions": ["2026-11-30", "2026-12-01"], "excluded_id": 5,
            "excluded_link": 0, "rest_requests": 0, "candidate_count": 0, "unscanned": 0, "result": "all_recent",
        })

    def test_history_boundary_legacy_links_unpublished_deleted_and_database_scope(self):
        with closing(sqlite3.connect(self.db)) as db:
            initialize(db)
            seed_edition(db, "2026-11-29", [
                project("github:1", "https://github.com/example-org/recreated"),
                project("github:0", "https://GitHub.com/Old/Project/?utm_source=example"),
                project("legacy/branch", "https://github.com/Old/Other/tree/main"),
                project("legacy/foreign", "https://github.com.example.org/Old/Other"),
            ])
            seed_edition(db, "2026-11-30", [project("github:2", "https://github.com/old/deleted")])
            seed_edition(db, "2026-12-01", [], published=True)
            with db:
                remove_unpublished_issue(db, "2026-11-30")
            seed_edition(db, "2026-11-30", [project("github:3", "https://github.com/old/draft")], published=False)
        history = RuntimeSettings(self.db).github_history(str(DAY))
        self.assertEqual(history, RecentGitHub(("2026-11-29", "2026-12-01"), frozenset({1}), frozenset({"old/project"})))
        self.assertTrue(history.matches("github:1", ["https://github.com/new/renamed"]))
        self.assertTrue(history.matches("github:4", ["https://github.com/old/project"]))
        self.assertFalse(history.matches("github:4", ["https://github.com/example-org/recreated"]))
        other = RuntimeSettings(self.root / "other.sqlite3")
        other.initialize()
        self.assertEqual(other.github_history(str(DAY)), RecentGitHub())

    def test_fixed_ranking_backfill_cap_legacy_redirect_and_api_failure(self):
        history = RecentGitHub(("2026-12-01",), frozenset(range(1, 6)), frozenset({"renamed/project"}))
        requests = []

        def respond(request):
            slug = request.url.path.rsplit("/", 1)[-1]
            requests.append(slug)
            if slug == "project-7":
                return httpx.Response(301, headers={"Location": "/repos/renamed/redirected-7"})
            if slug == "redirected-7":
                return response_repo(7, "renamed/project")
            number = int(slug.split("-")[-1])
            return response_repo(number, f"example-org/{slug}") if number in {6, 8, 31} else httpx.Response(404)

        with httpx.Client(transport=httpx.MockTransport(respond)) as client:
            rows, status = collect_repositories(client, RANKED, Window.for_date(DAY), Budget(), None, history=history)
        self.assertEqual([(r["repo_id"], r["stars_count"]) for r in rows], [(6, 94), (8, 92)])
        self.assertEqual(requests, ["project-6", "project-7", "redirected-7",
                                    *[f"project-{n}" for n in range(8, 31)]])
        summary = status["dedup"]
        self.assertEqual((summary["excluded_id"], summary["excluded_link"], summary["rest_requests"],
                          summary["result"]), (5, 1, len(requests), "insufficient"))
        with httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(503))) as client:
            budget = Budget()
            with patch.object(budget, "wait", return_value=False), self.assertRaises(CollectionError) as failure:
                collect_repositories(client, RANKED[:6], Window.for_date(DAY), budget, None, history=history)
        self.assertEqual(failure.exception.collection_code, "github_unavailable")

    def test_collect_cli_uses_selected_db_before_contacting_github(self):
        with closing(sqlite3.connect(self.db)) as db:
            initialize(db)
            seed_edition(db, PREVIOUS, [project(f"github:{n}", f"https://github.com/old/project-{n}")
                                       for n in range(1, 6)])
        candidates = self.root / "candidates.json"
        args = ["--date", str(DAY), "--db", str(self.db), "--output", str(candidates)]
        with offline_collection(RANKED) as requests:
            self.assertEqual(collect_main(args), 0)
            data = json.loads(candidates.read_bytes())
            self.assertEqual([row["repo_id"] for row in data["candidates"]["github"]], list(range(6, 11)))
            self.assertEqual(requests, [f"/repos/example-org/project-{n}" for n in range(6, 11)])
            self.assertEqual(data["collection_status"]["github"]["dedup"]["unscanned"], 20)
        saved = candidates.read_bytes()
        with (patch.object(RuntimeSettings, "github_history", side_effect=sqlite3.OperationalError),
              patch("ai_signal.collection.collect_archives") as archive):
            self.assertEqual(collect_main(args), 1)
            archive.assert_not_called()
        self.assertEqual(candidates.read_bytes(), saved)

    def test_approved_conflict_preserves_preview_and_requires_new_version(self):
        identity = fixture_repository_id(PREVIOUS)
        fresh = False

        def collect(day, path, **options):
            repo_fixture(day, path, number=900 if fresh else identity, **options)

        with (patch("ai_signal.production.collect", side_effect=collect) as collection,
              patch("ai_signal.production.analyze", side_effect=model_fixture)):
            first = self.workflow.run_task(DAY)
            self.assertEqual(first["draft_version"], 1)
            self.workflow.submit_publication(DAY, 1)
            with patch("ai_signal.publish.mark_published", side_effect=OSError("fixture interruption")):
                with self.assertRaises(PublicationFailure):
                    publish(PREVIOUS, self.db, self.output)
            public = self.output.read_bytes()
            old = self.workflow.read_draft(DAY, 1).items
            self.assertTrue(self.workflow.process_next())
            self.assertEqual(self.output.read_bytes(), public)
            with self.workflow.read_database() as db:
                self.assertEqual(db.execute("SELECT error FROM publication_approvals").fetchone()[0], CONFLICT)
                self.assertIsNone(read_edition(db, str(DAY))[0])
            self.assertEqual(self.workflow.read_draft(DAY, 1).items, old)
            with self.assertRaises(ActionConflict):
                self.workflow.submit_publication(DAY, 1, retry=True)
            fresh = True
            self.workflow.submit_action(DAY, "regenerate", version=1)
            self.assertTrue(self.workflow.process_next())
            self.assertEqual(collection.call_count, 3)
            self.assertEqual(self.workflow.get_task(DAY)["draft_version"], 2)
            self.assertEqual(self.workflow.read_draft(DAY, 1, allow_previous=True).items, old)
            self.assertEqual(self.output.read_bytes(), public)
            self.workflow.submit_publication(DAY, 2)
            self.assertTrue(self.workflow.process_next())
        with self.workflow.read_database() as db:
            edition, items = read_edition(db, str(DAY))
            self.assertIsNotNone(edition["published_at_utc"])
            self.assertEqual(next(row["dedupe_key"] for row in items if row["section"] == "github"), "github:900")

    @unittest.skipUnless(create_app, "需要安装 workbench 可选依赖")
    def test_confirmed_remake_collects_after_conflicting_edition_is_deleted_and_worker_reopens(self):
        app = create_app(self.workflow)
        client = app.test_client()
        issue = f"/issues/{DAY}"
        delete = f"/issues/{PREVIOUS}/delete"
        identity = fixture_repository_id(PREVIOUS)

        def post(path, **fields):
            with client.session_transaction() as session:
                csrf = session["csrf"]
            return client.post(path, data={"csrf": csrf, **fields})

        def collect_conflicting(day, path, **options):
            repo_fixture(day, path, number=identity, **options)

        with (patch("ai_signal.production.collect", side_effect=collect_conflicting) as collect,
              patch("ai_signal.production.analyze", side_effect=model_fixture) as analyze):
            self.workflow.run_task(DAY)
            old = self.workflow.read_draft(DAY, 1)
            original = old.candidates_path.read_bytes()
            publish(PREVIOUS, self.db, self.output)

            self.assertEqual(client.get(f"{issue}/preview?version=1").status_code, 200)
            self.assertEqual(post(f"{issue}/publish", version=1).status_code, 303)
            self.assertTrue(self.workflow.process_next())
            with self.workflow.read_database() as db:
                self.assertEqual(db.execute("SELECT error FROM publication_approvals").fetchone()[0], CONFLICT)

            confirmation = client.get(delete)
            token = re.search(rb'name="confirmation" value="([^"]+)"', confirmation.data)[1].decode()
            self.assertEqual(post(delete, confirmation=token).status_code, 303)
            self.assertEqual(RuntimeSettings(self.db).github_history(str(DAY)), RecentGitHub())
            preview = client.get(f"{issue}/preview?version=1").text
            self.assertIn("将从采集重新开始", preview)

            collect.reset_mock()
            collect.side_effect = make_candidates
            analyze.reset_mock()
            self.assertEqual(post(f"{issue}/regenerate", version=1).status_code, 303)
            self.assertEqual(self.workflow.get_task(DAY)["draft_version"], 1)
            collect.assert_not_called()

            worker = DraftWorkflow(self.db, self.output)
            worker.initialize_storage()
            self.assertTrue(worker.process_next())
            collect.assert_called_once()
            analyze.assert_called_once()
            ready = worker.get_task(DAY)
            self.assertEqual((ready["status"], ready["draft_version"]), ("ready_for_review", 2))
            new = worker.read_draft(DAY, 2)
            self.assertNotEqual(new.candidates_path, old.candidates_path)
            self.assertEqual(collect.call_args.args[:2], (DAY, new.candidates_path))
            self.assertEqual(old.candidates_path.read_bytes(), original)
            self.assertEqual(worker.read_draft(DAY, 1, allow_previous=True).items, old.items)
            self.assertNotIn('data-open-dialog="confirm-publication"', client.get(f"{issue}/preview?version=1").text)
            self.assertEqual(post(f"{issue}/publish", version=1).status_code, 409)
            self.assertEqual(post(f"{issue}/retry", version=2).status_code, 409)
            self.assertFalse(worker.process_next())
            self.assertFalse(self.output.exists())
            with worker.read_database() as db:
                self.assertEqual([tuple(row) for row in db.execute(
                    "SELECT version, status, error FROM publication_approvals",
                )], [(1, "failed", CONFLICT)])

            self.assertIn("确认重新整理", client.get(f"{issue}/preview?version=2").text)
            collect.reset_mock()
            self.assertEqual(post(f"{issue}/regenerate", version=2).status_code, 303)
            self.assertTrue(worker.process_next())
            collect.assert_not_called()
            self.assertEqual(worker.read_draft(DAY, 3).candidates_path, new.candidates_path)

    def test_deleted_edition_only_matches_in_restored_snapshot(self):
        with (patch("ai_signal.production.collect", side_effect=make_candidates),
              patch("ai_signal.production.analyze", side_effect=model_fixture)):
            publish(PREVIOUS, self.db, self.output)
        snapshot = self.root / "backups" / str(PREVIOUS)
        marker = verify_snapshot(snapshot)
        with self.workflow.read_database() as db:
            proof, _, _, _, _ = deletion_state(db, str(PREVIOUS), marker, output=self.output, private=self.root)
        self.assertTrue(proof)
        self.assertTrue(self.workflow.delete_issue(PREVIOUS, "", proof).complete)
        self.assertEqual(RuntimeSettings(self.db).github_history(str(DAY)), RecentGitHub())
        self.assertEqual(verify_snapshot(snapshot), marker)
        recovery = DraftWorkflow(self.root / "restored" / "ai_signal.sqlite3",
                                 self.root / "restored" / "public" / "index.html")
        recovery.output.parent.mkdir(parents=True)
        copyfile(snapshot / "ai_signal.sqlite3", recovery.db_path)
        copyfile(snapshot / "index.html", recovery.output)
        recovery.initialize_storage()
        ranked = [RankedRepo(fixture_repository_id(PREVIOUS), "example-org/renamed", 10)]
        candidates = self.root / "candidates.json"
        with offline_collection(ranked) as requested:
            for db in (recovery.db_path, self.db):
                self.assertEqual(collect_main(["--date", str(DAY), "--db", str(db),
                                               "--output", str(candidates)]), 0)
                summary = json.loads(candidates.read_bytes())["collection_status"]["github"]["dedup"]
                restored = db == recovery.db_path
                self.assertEqual(summary["editions"], [str(PREVIOUS)] if restored else [])
                self.assertEqual(summary["excluded_id"], int(restored))
            self.assertEqual(requested, ["/repos/example-org/renamed"])

    def test_cli_retry_keeps_stale_prepared_until_new_draft_validates(self):
        identity = fixture_repository_id(PREVIOUS)
        with (patch("ai_signal.production.collect", side_effect=make_candidates) as collection,
              patch("ai_signal.production.analyze", side_effect=model_fixture)):
            publish(PREVIOUS, self.db, self.output)
            public = self.output.read_bytes()
            old = project(f"github:{identity}", "https://github.com/old/renamed")
            with self.workflow._write_database() as db:
                seed_edition(db, DAY, [old], published=False)
            with self.assertRaises(PublicationFailure) as failure:
                publish(DAY, self.db, self.output)
            self.assertEqual(publication_error_code(failure.exception.__cause__), CONFLICT)
            collection.assert_called_once()
            with patch("ai_signal.production.analyze", side_effect=ValueError("fixture failure")):
                with self.assertRaises(PublicationFailure):
                    publish(DAY, self.db, self.output)
            self.assertEqual(self.output.read_bytes(), public)
            with self.workflow.read_database() as db:
                edition, items = read_edition(db, str(DAY))
                self.assertIsNone(edition["published_at_utc"])
                self.assertEqual(items[0]["dedupe_key"], old.dedupe_key)
            publish(DAY, self.db, self.output)
        with self.workflow.read_database() as db:
            edition, items = read_edition(db, str(DAY))
            self.assertIsNotNone(edition["published_at_utc"])
            self.assertEqual(next(i["dedupe_key"] for i in items if i["section"] == "github"),
                             f"github:{fixture_repository_id(DAY)}")

    def test_scheduled_retry_recollects_after_history_changes(self):
        history_id = fixture_repository_id(PREVIOUS)
        new_id = fixture_repository_id(DAY)

        def collect(day, path, **options):
            history = options["settings"].github_history(str(day))
            repo_fixture(day, path, number=new_id if history_id in history.ids else history_id, **options)

        for stage, blocked in (("store", "save_edition"), ("render", "render_page")):
            with self.subTest(stage=stage):
                now = beijing("2026-12-02T08:14")
                root = self.root / stage
                db_path, output = root / "site.sqlite3", root / "public" / "index.html"
                schedule = ScheduledExecution(db_path, output, clock=lambda: now)
                schedule.initialize_storage()
                schedule.save_schedule(True, "08:15")
                now = beijing("2026-12-02T08:16")
                with (patch("ai_signal.production.collect", side_effect=collect) as collection,
                      patch("ai_signal.production.analyze", side_effect=model_fixture)):
                    with patch(f"ai_signal.publish.{blocked}", side_effect=ValueError("fixture interruption")):
                        self.assertTrue(schedule.process_next())
                    failed, = schedule.run_history()
                    self.assertEqual((failed.status, failed.attempts[0].failure_stage), ("failed", stage))
                    publish(PREVIOUS, db_path, output)
                    schedule.submit_retry(failed.trigger.scheduled_at_utc, 1, action="retry")
                    self.assertTrue(schedule.process_next())
                    self.assertEqual(collection.call_count, 3)
                    settled, = schedule.run_history()
                    self.assertEqual([attempt.status for attempt in settled.attempts], ["failed", "published"])
                with schedule.workflow.read_database() as db:
                    _, rows = read_edition(db, str(DAY))
                    self.assertEqual([row["dedupe_key"] for row in rows if row["section"] == "github"],
                                     [f"github:{new_id}"])
