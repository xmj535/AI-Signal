import io
import json
import os
import sys
import unittest
from copy import deepcopy
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import httpx

from ai_signal.__main__ import main
from ai_signal.analysis import MAX_EVIDENCE_BYTES, analyze
from ai_signal.analysis_data import assemble_item, load_analysis_input
from ai_signal.analysis_diagnostics import AnalysisError
from ai_signal.brief import read_item
from ai_signal.collection_http import Budget
from ai_signal.deepseek import ENDPOINT, MAX_ATTEMPTS, MAX_TOKENS
from ai_signal.production import read_publication_draft


FIXTURES = Path(__file__).parent / "fixtures" / "analysis"
KEY = "sk-test-not-a-credential"
USAGE = {"prompt_tokens": 260, "completion_tokens": 135, "total_tokens": 395}
OLD = b'{"previous":true}\n'


def fixture(name):
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def completion(content, finish="stop"):
    if isinstance(content, dict):
        content = json.dumps(content, ensure_ascii=False)
    return httpx.Response(200, json={
        "choices": [{"message": {"content": content}, "finish_reason": finish}],
        "usage": {**USAGE, "untrusted": KEY},
    })


def four_politics_items(candidates, reply):
    original = candidates["candidates"]["politics"][0]
    template = reply["sections"]["politics"]["items"][0]
    candidates["candidates"]["politics"] = []
    rows = []
    for number in range(1, 5):
        candidate = deepcopy(original)
        title = f"时事核验样例 {number}"
        identifier = f"politics:review-{number}"
        candidate.update(id=identifier, title=title)
        candidate["sources"][0].update(url=f"https://example.org/world/review-{number}", title=title)
        candidates["candidates"]["politics"].append(candidate)
        rows.append({**template, "title": title, "candidate_ids": [identifier], "source_ids": [identifier + "#1"]})
    reply["sections"]["politics"]["items"] = rows
    return candidates, reply


def fixture_settings(path, token=KEY):
    from ai_signal.runtime_settings import RuntimeSettings

    settings = RuntimeSettings(path)
    settings.initialize()
    store = settings.credential("deepseek")
    current = store.read()
    if token and current.value != token:
        store.save(current.version, token)
    if not token and current.value:
        store.clear(current.version)
    return settings


def run_with_transport(input_path, output_path, respond, *, token=KEY, model=""):
    requests = []
    client_class = httpx.Client

    def recording_handler(request):
        requests.append(request)
        return respond(request)

    def client_factory(**options):
        return client_class(transport=httpx.MockTransport(recording_handler), **options)

    with TemporaryDirectory() as directory:
        db = Path(directory) / "analysis.sqlite3"
        fixture_settings(db, token)
        arguments = ["ai_signal", "analyze", "--db", str(db), "--input", str(input_path), "--output", str(output_path)]
        stdout, stderr = io.StringIO(), io.StringIO()
        with (patch.object(sys, "argv", arguments),
              patch.dict(os.environ, {"DEEPSEEK_API_KEY": "ignored-env-fixture", "DEEPSEEK_MODEL": model}),
              patch("ai_signal.analysis.httpx.Client", side_effect=client_factory),
              redirect_stdout(stdout), redirect_stderr(stderr)):
            exit_code = main()
    return exit_code, stdout.getvalue(), stderr.getvalue(), requests


class AnalysisTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.input = Path(directory.name) / "candidates.json"
        self.output = Path(directory.name) / "analysis.json"
        self.write_input(fixture("candidates.json"))
        self.output.write_bytes(OLD)

    def write_input(self, data):
        self.input.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")

    def invoke(self, respond, **options):
        return run_with_transport(self.input, self.output, respond, **options)

    def assert_failed(self, result, diagnostic, attempts):
        exit_code, stdout, stderr, requests = result
        self.assertEqual(exit_code, 1, stderr)
        self.assertIn(diagnostic, stderr)
        self.assertEqual(len(requests), attempts)
        self.assertNotIn(KEY, stdout + stderr)
        self.assertEqual(self.output.read_bytes(), OLD)

    def result(self):
        return json.loads(self.output.read_text(encoding="utf-8"))

    def test_model_trims_only_after_validating_every_item_and_saved_drafts_remain_strict(self):
        candidates, reply = four_politics_items(fixture("candidates.json"), fixture("reply.json"))
        self.write_input(candidates)
        code, _, stderr, requests = self.invoke(lambda _: completion(reply))
        self.assertEqual(code, 0, stderr)
        system = json.loads(requests[0].content)["messages"][0]["content"]
        for text in ("GitHub 最多 5 条", "全球时事最多 3 条", "全球科技最多 3 条"):
            self.assertIn(text, system)
        result = self.result()
        self.assertEqual(result["trimmed_sections"], {"politics": {"original": 4, "kept": 3}})
        self.assertEqual([row["title"] for row in result["items"] if row["section"] == "politics"],
                         [f"时事核验样例 {number}" for number in range(1, 4)])
        read_publication_draft(self.input, self.output, result["edition_date"])

        # A plausible saved draft containing a fourth valid entry must still be rejected.
        edition = load_analysis_input(self.input)
        result["items"].insert(-1, assemble_item(reply["sections"]["politics"]["items"][3],
                                                  "politics", edition.candidates["politics"], set(), 4))
        result["section_status"]["politics"]["item_count"] = 4
        self.output.write_text(json.dumps(result), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "超过条数上限"):
            read_publication_draft(self.input, self.output, result["edition_date"])

    def test_fourth_politics_item_with_invalid_source_is_rejected(self):
        candidates, reply = four_politics_items(fixture("candidates.json"), fixture("reply.json"))
        self.write_input(candidates)
        cases = (
            ("source_ids", ["untrusted-reference"], "source_outside_candidates"),
            ("title", "", "invalid_field"),
        )
        for field, value, reason in cases:
            with self.subTest(field=field):
                invalid = deepcopy(reply)
                invalid["sections"]["politics"]["items"][3][field] = value
                with (patch.dict(os.environ, {"DEEPSEEK_MODEL": ""}),
                      patch("ai_signal.analysis.request_completion", return_value=completion(invalid).json()),
                      redirect_stdout(io.StringIO()), self.assertRaises(AnalysisError) as failure):
                    analyze(self.input, self.output, settings=fixture_settings(self.output.with_suffix(".sqlite3")))
                summary = failure.exception.summary
                self.assertEqual((summary["validation_section"], summary["validation_item"],
                                  summary["validation_field"], summary["validation_reason"]),
                                 ("politics", 4, field, reason))
                self.assertEqual((summary["finish_reason"], summary["usage"]), ("stop", USAGE))
                self.assertNotIn("untrusted-reference", str(summary))
                self.assertEqual(self.output.read_bytes(), OLD)

    def test_cli_json_mode_merges_citations_and_refills_original_fields(self):
        reply = fixture("reply.json")
        reply["sections"]["github"]["items"][0].update(
            stars_count=999, sources=[{"url": "https://example.com/from-model"}]
        )
        code, stdout, stderr, requests = self.invoke(lambda _: completion(reply))
        self.assertEqual(code, 0, stderr)
        self.assertIn("deepseek-flash", stdout)
        self.assertIn("total_tokens", stdout)
        self.assertNotIn(KEY, stdout)
        request, = requests
        self.assertEqual((request.method, str(request.url)), ("POST", ENDPOINT))
        self.assertEqual(request.headers["Authorization"], f"Bearer {KEY}")
        body = json.loads(request.content)
        self.assertEqual(body["model"], "deepseek-flash")
        self.assertEqual(body["response_format"], {"type": "json_object"})
        self.assertEqual(body["max_tokens"], MAX_TOKENS)
        system, user = body["messages"]
        self.assertEqual((system["role"], user["role"]), ("system", "user"))
        self.assertIn("JSON 示例", system["content"])
        evidence = json.loads(user["content"])
        self.assertNotIn("url", evidence["candidates"]["github"][0]["sources"][0])
        self.assertEqual(evidence["candidates"]["github"][0]["sources"][0]["source_id"], "github:11#1")

        upstream = fixture("candidates.json")
        result = self.result()
        for field in ("edition_date", "window_start_utc", "window_end_utc"):
            self.assertEqual(result[field], upstream[field])
        self.assertEqual(result["usage"], USAGE)
        self.assertEqual(result["attempts"], 1)
        self.assertGreaterEqual(result["elapsed_seconds"], 0)
        self.assertEqual([item["section"] for item in result["items"]], ["github", "politics", "technology"])
        github, politics, technology = result["items"]
        self.assertEqual(github["dedupe_key"], "github:11")
        self.assertEqual(github["stars_count"], 54)
        self.assertEqual(github["stars_source"], upstream["candidates"]["github"][0]["stars_source"])
        self.assertEqual(github["sources"][0]["url"], upstream["candidates"]["github"][0]["sources"][0]["url"])
        self.assertEqual(politics["candidate_ids"], ["politics:shared-warning", "politics:warning-drill"])
        self.assertEqual(politics["unconfirmed"], "演练日期待公布。")
        for actual, original in zip(politics["sources"], upstream["candidates"]["politics"], strict=True):
            self.assertEqual({key: actual[key] for key in original["sources"][0]}, original["sources"][0])
        self.assertEqual(technology["sources"][0]["time_field"], "updated")
        self.assertEqual(result["section_status"]["politics"]["item_count"], 1)

        # A different model citation order cannot change the merged dedupe key.
        reply["sections"]["politics"]["items"][0]["candidate_ids"].reverse()
        code, _, stderr, _ = self.invoke(lambda _: completion(reply))
        self.assertEqual(code, 0, stderr)
        self.assertEqual(self.result()["items"][1]["dedupe_key"], politics["dedupe_key"])

    def test_explicit_model_is_sent_to_deepseek_without_changing_legacy_cli_environment(self):
        client_class = httpx.Client

        def unavailable(request):
            self.assertEqual(json.loads(request.content)["model"], "deepseek-v4-pro")
            return httpx.Response(400, json={"error": {"message": KEY + " model not available"}})

        with (patch.dict(os.environ, {"DEEPSEEK_MODEL": "deepseek-chat"}),
              patch("ai_signal.analysis.httpx.Client", side_effect=lambda **options: client_class(
                  transport=httpx.MockTransport(unavailable), **options))):
            with self.assertRaises(AnalysisError) as failure:
                analyze(self.input, self.output, model="deepseek-v4-pro",
                        settings=fixture_settings(self.output.with_suffix(".sqlite3")))
            self.assertIn("HTTP 400", str(failure.exception))
            self.assertNotIn(KEY, str(failure.exception))
            self.assertEqual(self.output.read_bytes(), OLD)
            self.assertEqual(os.environ["DEEPSEEK_MODEL"], "deepseek-chat")

        code, _, stderr, requests = self.invoke(lambda _: completion(fixture("reply.json")), model="deepseek-chat")
        self.assertEqual(code, 0, stderr)
        request, = requests
        self.assertEqual(json.loads(request.content)["model"], "deepseek-chat")
        self.assertEqual(self.result()["model"], "deepseek-chat")

    def test_cli_deduplicates_article_anchors_and_preserves_citations(self):
        data = fixture("candidates.json")
        first, second = data["candidates"]["politics"]
        first["sources"][0]["url"] = "https://example.org/world?id=42#exercise"
        second["sources"][0]["url"] = "https://EXAMPLE.ORG:443/world?id=42#date"
        self.write_input(data)

        code, _, stderr, _ = self.invoke(lambda _: completion(fixture("reply.json")))
        self.assertEqual(code, 0, stderr)
        politics = next(item for item in self.result()["items"] if item["section"] == "politics")
        validated = read_item(politics, "politics")
        self.assertEqual(len(validated.sources), 1)
        self.assertEqual(validated.sources[0].normalized_url, "https://example.org/world?id=42")
        source, = politics["sources"]
        self.assertEqual(source["url"], first["sources"][0]["url"])
        references = [source, *source["additional_references"]]
        self.assertEqual(len(references), 2)
        for reference, candidate in zip(references, (first, second), strict=True):
            self.assertEqual(reference["source_id"], f'{candidate["id"]}#1')
            self.assertEqual(reference["candidate_id"], candidate["id"])
            expected = candidate["sources"][0]
            self.assertEqual({key: reference[key] for key in expected}, expected)

    def test_healthy_empty_and_insufficient_evidence_are_distinct(self):
        data = fixture("candidates.json")
        data["candidates"]["technology"] = []
        data["collection_status"]["technology"]["status"] = "empty"
        self.write_input(data)
        reply = fixture("reply.json")
        reply["sections"]["technology"] = {"items": [], "empty_reason": None}
        reply["sections"]["politics"] = {"items": [], "empty_reason": "两篇报道缺少可核对的细节。"}
        code, _, stderr, _ = self.invoke(lambda _: completion(reply), model="deepseek-v4-pro")
        self.assertEqual(code, 0, stderr)
        self.assertEqual(self.result()["model"], "deepseek-v4-pro")
        states = self.result()["section_status"]
        self.assertEqual(states["technology"]["reason"], "no_candidates")
        self.assertEqual(states["politics"]["reason"], "insufficient_evidence")
        self.assertEqual(states["politics"]["detail"], "两篇报道缺少可核对的细节。")
        self.assertEqual([item["section"] for item in self.result()["items"]], ["github"])

    def test_invalid_input_is_rejected_before_request(self):
        for kind, reason in (
            ("window", "UTC 窗口"), ("missing", "三个栏目"), ("coverage", "未完整覆盖"),
            ("source", "HTTP(S)"), ("time", "窗口内的 UTC 时间"), ("time_field", "时间依据无效"),
            ("duplicate", "候选 ID 重复"), ("repo", "仓库 ID 无效"), ("stars", "Stars 数值无效"),
            ("failed", "整栏订阅源采集失败"),
        ):
            with self.subTest(kind=kind):
                data = fixture("candidates.json")
                repo = data["candidates"]["github"][0]
                source = data["candidates"]["technology"][0]["sources"][0]
                if kind == "window":
                    data["window_start_utc"] = "2026-11-19T00:01:00Z"
                elif kind == "missing":
                    del data["candidates"]["politics"]
                elif kind == "coverage":
                    data["collection_status"]["github"]["archive"]["validated_hours"] = 23
                elif kind == "source":
                    source["url"] = "file:///unsafe"
                elif kind == "time":
                    source["time_utc"] = data["window_end_utc"]
                elif kind == "time_field":
                    source["time_field"] = "unknown"
                elif kind == "duplicate":
                    data["candidates"]["github"].append(repo)
                elif kind == "repo":
                    repo["repo_id"] = 22
                elif kind == "stars":
                    repo["stars_count"] = True
                else:
                    data["collection_status"]["technology"]["sources"][0]["status"] = "failed"
                self.write_input(data)
                self.assert_failed(self.invoke(lambda _: self.fail("unexpected HTTP request")), reason, 0)

    def test_missing_credentials_and_evidence_limit_prevent_request(self):
        no_request = lambda _: self.fail("unexpected HTTP request")
        self.assert_failed(self.invoke(no_request, token=""), "未配置 DeepSeek API Key", 0)
        with patch("ai_signal.analysis.MAX_EVIDENCE_BYTES", 1):
            self.assert_failed(self.invoke(no_request), "证据资料超过", 0)

    def test_evidence_projection_bounds_summary_and_keeps_ids(self):
        data = fixture("candidates.json")
        data["candidates"]["technology"][0]["sources"][0]["summary"] = "传感器" * 450
        self.write_input(data)
        code, _, stderr, requests = self.invoke(lambda _: completion(fixture("reply.json")))
        self.assertEqual(code, 0, stderr)
        evidence = json.loads(requests[0].content)["messages"][1]["content"]
        self.assertLess(len(evidence.encode()), MAX_EVIDENCE_BYTES)
        source = json.loads(evidence)["candidates"]["technology"][0]["sources"][0]
        self.assertEqual(source["source_id"], "technology:sensors#1")
        self.assertEqual(len(source["summary"]), 600)

    def test_bad_model_citations_missing_section_and_duplicate_selection_fail(self):
        for kind, reason in (
            ("unknown", "未知或跨栏"), ("cross_section", "未知或跨栏"),
            ("unknown_source", "来源 ID 不属于"), ("unselected_source", "来源 ID 不属于"),
            ("duplicate", "重复使用已选候选"), ("missing", "三个栏目"), ("empty_reason", "空栏原因"),
            ("no_sources", "缺少 source_ids"),
        ):
            with self.subTest(kind=kind):
                reply = fixture("reply.json")
                sections = reply["sections"]
                item = sections["politics"]["items"][0]
                if kind == "unknown":
                    item["candidate_ids"] = ["politics:unknown"]
                elif kind == "cross_section":
                    item["candidate_ids"] = ["technology:sensors"]
                elif kind == "unknown_source":
                    item["source_ids"] = ["politics:warning-drill#9"]
                elif kind == "unselected_source":
                    item["candidate_ids"].pop()
                elif kind == "duplicate":
                    sections["politics"]["items"].append(item)
                elif kind == "missing":
                    del sections["technology"]
                elif kind == "empty_reason":
                    sections["politics"]["items"].clear()
                else:
                    item["source_ids"] = []
                self.assert_failed(self.invoke(lambda _: completion(reply)), reason, 1)

    def test_blank_truncated_and_invalid_model_or_http_json_fail(self):
        for response, reason in (
            (completion(" \n "), "空白内容"),
            (completion('{"sections":', finish="length"), "输出截断"),
            (completion("invalid json " + KEY), "DeepSeek 输出 JSON 格式无效"),
            (httpx.Response(200, content=b"<html>error</html>"), "HTTP 响应 JSON 格式无效"),
        ):
            with self.subTest(reason=reason):
                self.assert_failed(self.invoke(lambda _: response), reason, 1)

    def test_retry_limit_and_retry_after(self):
        responses = iter([httpx.Response(429, headers={"Retry-After": "7"}), httpx.Response(503),
                          completion(fixture("reply.json"))])
        with patch.object(Budget, "wait", return_value=True) as wait:
            code, _, stderr, requests = self.invoke(lambda _: next(responses))
        self.assertEqual(code, 0, stderr)
        self.assertEqual(len(requests), MAX_ATTEMPTS)
        self.assertEqual([call.args[0] for call in wait.call_args_list], [7, 4])
        self.assertEqual(self.result()["attempts"], MAX_ATTEMPTS)

        self.output.write_bytes(OLD)

        def timeout(request):
            raise httpx.ReadTimeout(KEY, request=request)

        with patch.object(Budget, "wait", return_value=True) as wait:
            self.assert_failed(self.invoke(timeout), "请求超时", MAX_ATTEMPTS)
        self.assertEqual(wait.call_count, MAX_ATTEMPTS - 1)
        response = httpx.Response(429, headers={"Retry-After": "99999"})
        self.assert_failed(self.invoke(lambda _: response), "重试等待超出总时限", 1)

    def test_auth_balance_and_other_permanent_statuses_are_not_retried(self):
        for status, reason in ((401, "鉴权失败"), (402, "余额不足"), (422, "HTTP 422")):
            with self.subTest(status=status):
                response = httpx.Response(status, json={"error": {"message": KEY}})
                self.assert_failed(self.invoke(lambda _: response), reason, 1)

    def test_rejects_credential_echo_in_generated_content(self):
        reply = fixture("reply.json")
        reply["sections"]["github"]["items"][0]["fact"] = "fixture echo " + KEY
        self.assert_failed(self.invoke(lambda _: completion(reply)), "不可保存的内容", 1)

    def test_failed_output_replacement_preserves_previous_file(self):
        replace = os.replace

        def deny_output(source, target):
            if target == self.output:
                raise PermissionError("替换失败")
            replace(source, target)

        with patch("ai_signal.file_output.os.replace", side_effect=deny_output):
            self.assert_failed(self.invoke(lambda _: completion(fixture("reply.json"))), "替换失败", 1)
        self.assertEqual(set(self.output.parent.iterdir()), {self.input, self.output})
