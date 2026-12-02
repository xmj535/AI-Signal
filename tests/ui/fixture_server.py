"""Serve the real workbench against a disposable, deterministic SQLite fixture."""

import json
import os
import re
import sqlite3
import sys
from contextlib import nullcontext
from datetime import UTC, date, datetime, timedelta
from itertools import count
from pathlib import Path
from threading import Event, Thread
from time import sleep
from unittest.mock import patch

import httpx
from flask import jsonify
from werkzeug.serving import make_server

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from ai_signal.analysis import analyze as analyze_deepseek
from ai_signal.analysis_data import load_analysis_input
from ai_signal.analysis_diagnostics import AnalysisError, AnalysisErrorCode
from ai_signal.collection_diagnostics import CollectionDiagnostics, collection_progress
from ai_signal.collection_http import CollectionError
from ai_signal.draft_workflow import DraftWorkflow
from ai_signal.file_output import write_text_atomically
from ai_signal.publish import publish
from ai_signal.production import read_publication_draft
from ai_signal.storage import remove_unpublished_issue
from ai_signal.workbench import create_app
from test_analysis import USAGE, completion, fixture, four_politics_items, fixture_settings
from test_draft_workflow import make_draft_with_usage
from test_github_dedup import DAY, PREVIOUS, RANKED, model_fixture, offline_collection, repo_fixture
from test_publish import fixture_repository_id, make_archive_candidates, make_archive_draft, selection_fixture


class FixtureTime(datetime):
    offset = timedelta()

    @classmethod
    def now(cls, tz=None):
        before_cutoff = os.environ.get("AI_SIGNAL_UI_BEFORE_CUTOFF") or os.environ.get("AI_SIGNAL_UI_SCHEDULE")
        fixed = cls(2026, 11, 21, 23, 45, tzinfo=UTC) if before_cutoff else cls(
            2026, 11, 22, 1, 0, tzinfo=UTC)
        fixed += cls.offset
        return fixed.astimezone(tz) if tz else fixed.replace(tzinfo=None)


def collect(day, path, *, settings=None):
    dates = {"2026-11-19": str(day - timedelta(days=1)), "2026-11-20": str(day)}
    candidates = fixture("candidates.json")
    if str(day) == "2026-11-25":
        candidates, _ = selection_fixture()
    if os.environ.get("AI_SIGNAL_UI_DRAFT_REVIEW") and str(day) == "2026-11-22":
        candidates, _ = four_politics_items(candidates, fixture("reply.json"))
    if str(day) != "2026-11-25":
        identity = fixture_repository_id(day)
        candidates["candidates"]["github"][0].update(id=f"github:{identity}", repo_id=identity)
    payload = json.dumps(candidates, ensure_ascii=False)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(re.sub(r"2026-11-(?:19|20)", lambda match: dates[match[0]], payload), encoding="utf-8")


def analyze(candidates, output, *, model=None, settings=None):
    day = load_analysis_input(candidates).edition_date
    if day == "2026-11-21" and output.stem == "1":
        error = AnalysisError(AnalysisErrorCode.INVALID_RESPONSE, "历史样例")
        error.summary = {"attempts": 1, "usage": None}
        raise error
    if day == "2026-11-19" or (day == "2026-11-21" and output.stem == "2"):
        return make_draft_with_usage(candidates, output, model=model)
    return analyze_deepseek(candidates, output, model=model, settings=settings)


def github_dedup_fixture(root, scenario):
    from ai_signal.collection import collect as actual_collect

    workflow = DraftWorkflow(root / "brief.sqlite3", root / "public" / "index.html")
    workflow.initialize_storage()
    FixtureTime.offset = timedelta(days=10)
    app = create_app(workflow, schedule_clock=lambda: FixtureTime.now(UTC))

    def old_collect(day, path, **options):
        repo_fixture(day, path, number=1, **options)

    with (patch("ai_signal.production.collect", side_effect=old_collect),
          patch("ai_signal.production.analyze", side_effect=model_fixture)):
        if scenario == "conflict":
            workflow.run_task(DAY)
        publish(PREVIOUS, workflow.db_path, workflow.output)

    ranking = {"full": RANKED, "few": RANKED[:3], "empty": RANKED[:1], "conflict": RANKED[:3]}[scenario]
    with (offline_collection(ranking), patch("ai_signal.production.collect", side_effect=actual_collect),
          patch("ai_signal.production.analyze", side_effect=model_fixture)):
        if scenario != "conflict":
            workflow.run_task(DAY)
        with make_server("127.0.0.1", 0, app, threaded=True) as server:
            thread = Thread(target=server.serve_forever, daemon=True)
            thread.start()
            with app.extensions["workbench_worker"]:
                (root / "port.txt").write_text(str(server.server_port), encoding="ascii")
                try:
                    sys.stdin.read()
                finally:
                    server.shutdown()
                    thread.join()


def main(root):
    if scenario := os.environ.get("AI_SIGNAL_UI_GITHUB_DEDUP"):
        return github_dedup_fixture(root, scenario)
    workflow = DraftWorkflow(root / "brief.sqlite3", root / "public" / "index.html")
    auth = None
    if os.environ.get("AI_SIGNAL_UI_AUTH"):
        from secrets import token_urlsafe
        from cryptography.fernet import Fernet
        import pyotp
        from ai_signal.auth import Auth

        auth_path = root / "auth" / "auth.sqlite3"
        clock_path = root / "auth-clock.txt"
        clock_path.write_text("1800000000", encoding="ascii")

        def auth_clock():
            return int(clock_path.read_text(encoding="ascii"))

        key = Fernet.generate_key()
        seed = pyotp.random_base32()
        password = token_urlsafe(24)
        auth = Auth(auth_path, key, clock=auth_clock, ready=False)
        auth.setup("admin", password, seed, pyotp.TOTP(seed).generate_otp(auth_clock() // 30))
        auth = Auth(auth_path, key, clock=auth_clock)
        (root / "auth-fixture.json").write_text(json.dumps({"password": password, "seed": seed}), encoding="utf-8")
    app = create_app(workflow, schedule_clock=lambda: FixtureTime.now(UTC), auth=auth)
    if os.environ.get("AI_SIGNAL_UI_LEGACY_ARTIFACTS"):
        legacy = root / "editions" / "2026-11-20"
        legacy.mkdir(parents=True)
        (legacy / "candidates.json").write_text("{}", encoding="utf-8")
    with patch("ai_signal.credentials.datetime", FixtureTime):
        fixture_settings(workflow.db_path, "ui-test-key")
    client_type = httpx.Client
    throttled = False
    draft_review_calls = 0
    timer_release = Event() if os.environ.get("AI_SIGNAL_UI_STAGE_TIMER") else None
    validation_timer = os.environ.get("AI_SIGNAL_UI_VALIDATION_TIMER")
    analysis_release, validation_release, controlled_validation = Event(), Event(), Event()
    schedule_mode = os.environ.get("AI_SIGNAL_UI_SCHEDULE")
    schedule_timer = os.environ.get("AI_SIGNAL_UI_SCHEDULE_TIMER")
    detail_errors = os.environ.get("AI_SIGNAL_UI_DETAIL_ERRORS")
    pending_deletion = os.environ.get("AI_SIGNAL_UI_PUBLISHED_DELETION") == "recovery"
    deletion_release = Event()
    if pending_deletion:
        @app.get("/fixture/release-deletion")
        def release_deletion():
            deletion_release.set()
            return "", 204

    def commit_deletion(db, day):
        if not deletion_release.is_set():
            raise sqlite3.OperationalError("fixture interruption after homepage swap")
        remove_unpublished_issue(db, day)

    collect_release = Event()
    schedule_requests = []
    if schedule_mode:
        @app.get("/fixture/schedule-clock/<int:minutes>")
        def advance_schedule(minutes):
            FixtureTime.offset = timedelta(minutes=minutes)
            app.extensions["workbench_worker"].wake.set()
            return "", 204

        @app.get("/fixture/schedule-requests")
        def requests_received():
            return jsonify(schedule_requests)
    if validation_timer or schedule_timer:
        @app.get("/fixture/release/<stage>")
        def release(stage):
            {"collect": collect_release, "analyze": analysis_release, "validate": validation_release}[stage].set()
            return "", 204

    def gather(day, path, *, settings=None):
        if detail_errors and day.day in (16, 17, 18):
            code = {16: "archive_missing", 17: "github_auth", 18: "github_rate_limit"}[day.day]
            raise CollectionError("fixture", code=code)
        if schedule_timer and str(day) == "2026-11-23":
            trace = CollectionDiagnostics()
            with (patch("ai_signal.collection_diagnostics.monotonic", side_effect=[0, .015]),
                  trace.step("archive", "archive_download")):
                collection_progress(expected_hours=24, validated_hours=23, attempts=26, failed_hours=[
                    {"hour": "2026-11-22-23", "attempts": 3, "error": "archive_missing"},
                ])
                raise CollectionError("测试档案缺失", code="archive_missing")
        if schedule_timer and str(day) == "2026-11-22":
            trace = CollectionDiagnostics()
            with (patch("ai_signal.collection_diagnostics.monotonic", side_effect=[0, 60]),
                  trace.step("archive", "archive_download")):
                collection_progress(expected_hours=24, validated_hours=12, attempts=12)
                if not collect_release.wait(timeout=35):
                    raise TimeoutError("测试未释放档案替身")
                collection_progress(expected_hours=24, validated_hours=24, attempts=24)
        if auth and str(day) == "2026-11-22":
            for _ in range(500):
                if (root / "auth-release.txt").exists():
                    break
                sleep(.05)
            else:
                raise TimeoutError("测试未释放认证场景的制作任务")
        return collect(day, path)

    def validate(candidates, draft, day):
        if schedule_timer and day == "2026-11-22" and not validation_release.wait(timeout=35):
            raise TimeoutError("测试未释放自动校验")
        return read_publication_draft(candidates, draft, day)

    def write_verification(path, content):
        if controlled_validation.is_set() and path.parent.parent.name == "2026-11-21":
            if not validation_release.wait(timeout=30):
                raise OSError("测试未释放校验阶段")
        write_text_atomically(path, content)

    if timer_release is not None:
        @app.get("/fixture/finish-analysis")
        def finish_analysis():
            FixtureTime.offset = timedelta(seconds=65)
            timer_release.set()
            return "", 204

    def respond(request):
        nonlocal throttled, draft_review_calls
        payload = json.loads(request.content)
        day = json.loads(payload["messages"][1]["content"])["edition_date"]
        model = payload["model"]
        if detail_errors and day == "2026-11-22":
            return httpx.Response(401, json={"error": "fixture authentication failure"})
        if schedule_mode:
            schedule_requests.append(day)
            if schedule_timer and day == "2026-11-22" and not analysis_release.wait(timeout=35):
                raise TimeoutError("测试未释放自动分析")
            if day == "2026-11-24":
                return httpx.Response(401, json={"error": "fixture authentication failure"})
        if validation_timer and day == "2026-11-21":
            controlled_validation.set()
            if not analysis_release.wait(timeout=30):
                raise TimeoutError("测试未释放模型替身")
        content = fixture("reply.json")
        if day == "2026-11-25":
            _, content = selection_fixture()
        draft_review = os.environ.get("AI_SIGNAL_UI_DRAFT_REVIEW") and day == "2026-11-22"
        if draft_review:
            _, content = four_politics_items(fixture("candidates.json"), content)
            draft_review_calls += 1
            if draft_review_calls in (1, 3):
                first = {"prompt_tokens": 8, "completion_tokens": 2, "prompt_cache_hit_tokens": 0}
                return httpx.Response(429, headers={"Retry-After": "0"},
                                      json={"usage": first if draft_review_calls == 1 else None})
            if draft_review_calls == 4:
                content["sections"]["politics"]["items"][3]["source_ids"] = ["unknown-source"]
        if day != "2026-11-25":
            identity = f"github:{fixture_repository_id(day)}"
            project = content["sections"]["github"]["items"][0]
            project.update(candidate_ids=[identity], source_ids=[identity + "#1"])
        if day == "2026-11-20" and model == "deepseek-flash":
            if not throttled:
                throttled = True
                return httpx.Response(429, headers={"Retry-After": "0"})
            content["sections"]["github"]["items"][0]["source_ids"] = ["unknown-source"]
        if day == "2026-11-20" and model == "deepseek-v4-pro":
            if timer_release is None:
                sleep(2.4)
            elif not timer_release.wait(timeout=30):
                raise TimeoutError("测试未释放模型替身")
        envelope = completion(content).json()
        usage = {**USAGE, "prompt_cache_hit_tokens": 100, "prompt_cache_miss_tokens": 160}
        if draft_review:
            usage = {"prompt_tokens": 10, "completion_tokens": 5, "prompt_cache_hit_tokens": 0}
        if day == "2026-11-22" and model == "deepseek-v4-pro":
            usage = dict.fromkeys(usage, 0)
        reported_model = "deepseek-unmapped" if day == "2026-11-20" and model == "deepseek-v4-pro" else model
        return httpx.Response(200, json={**envelope, "usage": usage, "model": reported_model})

    def credential_probe(service, secret):
        sleep(.45)
        return "auth" if secret == "demo-fail" else "ok"

    def feed_probe(url):
        sleep(.45)
        if "timeout" in url:
            return "unavailable"
        return "empty" if "empty.xml" in url else "ok"

    config_probes = os.environ.get("AI_SIGNAL_UI_CONFIG_PROBES")

    stage_clock = count()
    with (patch("ai_signal.draft_workflow.perf_counter", side_effect=lambda: next(stage_clock) * .01),
          patch("ai_signal.draft_workflow.write_text_atomically", side_effect=write_verification),
          patch("ai_signal.workbench.datetime", FixtureTime),
          patch("ai_signal.draft_workflow.datetime", FixtureTime),
          patch("ai_signal.task_records.datetime", FixtureTime),
          patch("ai_signal.publish.datetime", FixtureTime),
          patch("ai_signal.deepseek_usage.datetime", FixtureTime),
          patch("ai_signal.analysis.monotonic", return_value=0.0),
          patch("ai_signal.analysis.httpx.Client", side_effect=lambda **options: client_type(
              transport=httpx.MockTransport(respond), **options)),
          patch("ai_signal.production.collect", side_effect=gather),
          patch("ai_signal.production.read_publication_draft", side_effect=validate),
          patch("ai_signal.production.analyze", side_effect=analyze),
          patch("ai_signal.issue_deletion.remove_unpublished_issue", side_effect=commit_deletion) if pending_deletion else nullcontext(),
          patch("ai_signal.workbench_settings.probe_feed", side_effect=feed_probe) if config_probes else nullcontext(),
          patch("ai_signal.workbench_settings.probe_credential", side_effect=credential_probe) if config_probes else nullcontext()):
        with patch.dict(os.environ, {"DEEPSEEK_MODEL": ""}):
            if os.environ.get("AI_SIGNAL_UI_PUBLISHED_DELETION"):
                with (patch("ai_signal.production.collect", side_effect=make_archive_candidates),
                      patch("ai_signal.production.analyze", side_effect=make_archive_draft)):
                    for day in (19, 20, 21):
                        publish(date(2026, 11, day), workflow.db_path, workflow.output)
            else:
                publish(date(2026, 11, 19), workflow.db_path, workflow.output)
            if not schedule_mode and not os.environ.get("AI_SIGNAL_UI_PUBLISHED_DELETION"):
                for day in (20, 21):
                    workflow.run_task(date(2026, 11, day))
                workflow.retry_task(date(2026, 11, 21))
            if os.environ.get("AI_SIGNAL_UI_VALIDATION_RETRY"):
                with patch("ai_signal.draft_workflow.write_text_atomically", side_effect=OSError("fixture")):
                    workflow.run_task(date(2026, 11, 22))
            if detail_errors:
                for day in (16, 17, 18):
                    workflow.run_task(date(2026, 11, day))
                fixture_settings(workflow.db_path, "")
                workflow.run_task(date(2026, 11, 22))
                fixture_settings(workflow.db_path, "ui-test-key")
                interrupted = date(2026, 11, 15)
                try:
                    with patch("ai_signal.production.analyze", side_effect=SystemExit(23)):
                        workflow.run_task(interrupted)
                except SystemExit:
                    workflow.run_task(interrupted)
        if config_probes:
            fixture_settings(workflow.db_path, "")
        with make_server("127.0.0.1", 0, app, threaded=True) as server:
            thread = Thread(target=server.serve_forever, daemon=True)
            thread.start()
            # This fixture exercises manual recovery from the list, without racing the worker for its lock.
            with (nullcontext() if pending_deletion else app.extensions["workbench_worker"]):
                (root / "port.txt").write_text(str(server.server_port), encoding="ascii")
                try:
                    sys.stdin.read()
                finally:
                    if timer_release is not None:
                        timer_release.set()
                    analysis_release.set()
                    validation_release.set()
                    collect_release.set()
                    server.shutdown()
                    thread.join()


if __name__ == "__main__":
    main(Path(sys.argv[1]).resolve())
