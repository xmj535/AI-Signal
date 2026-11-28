import json
import re
import sqlite3
import sys
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime
from uuid import uuid4

from .analysis_diagnostics import AnalysisError, AnalysisErrorCode, MODEL_PATTERN, response_usage


RECOGNIZED_MODELS = {
    "deepseek-flash", "deepseek-v4-pro", "deepseek-v4-flash", "deepseek-v4-flash-vision-exp",
    "deepseek-v4.1-flash-1017", "deepseek-v4-pro-0813",
}
TOTAL_FIELDS = ("prompt_tokens", "completion_tokens", "total_tokens")
REQUEST_ID = re.compile(r"(?:chatcmpl-)?[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}")
request_ledger = ContextVar("deepseek_request_ledger", default=None)


def usage_counts(envelope: dict) -> tuple[dict, bool]:
    usage = {key: count for key, count in (response_usage(envelope) or {}).items() if count < 2**63}
    prompt, output, total = (usage.get(key) for key in TOTAL_FIELDS)
    hit, miss = (usage.get(f"prompt_cache_{kind}_tokens") for kind in ("hit", "miss"))
    if output is not None and total is not None and output > total:
        return usage, False
    if prompt is not None and total is not None and (
        prompt > total or (output is not None and prompt + output != total)
    ):
        return usage, False
    if prompt is not None and (hit or 0) + (miss or 0) > prompt:
        return usage, False
    if prompt is not None and hit is not None and miss is not None and hit + miss != prompt:
        return usage, False
    if prompt is not None:
        if hit is None and (miss is not None or prompt == 0):
            usage["prompt_cache_hit_tokens"] = prompt - (miss or 0)
        if miss is None and (hit is not None or prompt == 0):
            usage["prompt_cache_miss_tokens"] = prompt - (hit or 0)
    if total is None and prompt is not None and output is not None:
        usage["total_tokens"] = prompt + output
    return usage, True


def safe_identifier(value, pattern, api_key):
    return value if isinstance(value, str) and pattern.fullmatch(value) and api_key not in value else None


def utc_stamp(now):
    return now.isoformat(timespec="microseconds").replace("+00:00", "Z")


class RequestLedger:
    def __init__(self, db, edition_date: str, initiated_by: str, attempt_id: int | None):
        self.db = db
        self.edition_date = edition_date
        self.initiated_by = initiated_by
        self.attempt_id = attempt_id

    def begin(self, model: str, api_key: str, *, check_budget=None) -> str:
        request_id = uuid4().hex
        model = safe_identifier(model, MODEL_PATTERN, api_key)
        try:
            with self.db:
                self.db.execute("BEGIN IMMEDIATE")
                if check_budget is not None:
                    check_budget()
                self.db.execute(
                    """INSERT INTO deepseek_requests
                       (id, edition_date, initiated_by, attempt_id, model, started_at_utc, status)
                       VALUES (?, ?, ?, ?, ?, ?, 'pending')""",
                    (request_id, self.edition_date, self.initiated_by, self.attempt_id, model,
                     utc_stamp(datetime.now(UTC))),
                )
        except sqlite3.Error as error:
            raise AnalysisError(AnalysisErrorCode.REQUEST_RECORD_FAILED, "无法写入 AI 请求记录，未发出该次请求") from error
        return request_id

    def finish(self, request_id: str, status: str, api_key: str, *, http_status=None, envelope=None):
        envelope = envelope or {}
        usage, _ = usage_counts(envelope)
        for _ in range(3):
            try:
                self._finish(request_id, status, http_status, usage, "model" in envelope,
                             safe_identifier(envelope.get("model"), MODEL_PATTERN, api_key),
                             safe_identifier(envelope.get("id"), REQUEST_ID, api_key))
                return
            except sqlite3.Error:
                continue
        # The pre-request row remains available for review. Keep the response for draft validation.
        print("AI 请求结果记账未完成，已保留待确认记录。", file=sys.stderr)

    def _finish(self, request_id, status, http_status, usage, model_reported, response_model, response_id):
        with self.db:
            requested = self.db.execute("SELECT model FROM deepseek_requests WHERE id = ?", (request_id,)).fetchone()
            if response_model and response_model != requested["model"] and response_model.lower() not in RECOGNIZED_MODELS:
                response_model = None
            self.db.execute(
                """UPDATE deepseek_requests SET status = ?, http_status = ?, finished_at_utc = ?,
                   response_model_reported = ?, response_model = ?, response_id = ?, usage_json = ?
                   WHERE id = ? AND status = 'pending'""",
                (status, http_status, utc_stamp(datetime.now(UTC)), model_reported, response_model, response_id,
                 json.dumps(usage) if usage else None, request_id),
            )


@contextmanager
def record_requests(db, edition_date: str, initiated_by: str, attempt_id: int | None = None):
    token = request_ledger.set(RequestLedger(db, edition_date, initiated_by, attempt_id))
    try:
        yield
    finally:
        request_ledger.reset(token)


def summarize_usage(rows: list[dict], fields=TOTAL_FIELDS) -> tuple[dict, list[str]]:
    totals = {}
    incomplete = []
    for field in fields:
        known = [row["usage"][field] for row in rows if row["consistent"] and field in row["usage"]]
        totals[field] = sum(known) if known else None
        if len(known) < len(rows):
            incomplete.append(field)
    return totals, incomplete


def edition_usage(db, edition_date: str, task: dict | None, *, published: bool) -> dict:
    requests = []
    for result in db.execute(
        """SELECT id, edition_date, initiated_by, attempt_id, model, started_at_utc, finished_at_utc,
                  status, http_status, response_model, response_model_reported, response_id, usage_json
           FROM deepseek_requests WHERE edition_date = ? ORDER BY started_at_utc, rowid""", (edition_date,),
    ):
        row = dict(result)
        row["response_model_reported"] = bool(row["response_model_reported"] or row["response_model"])
        row["usage"], row["consistent"] = usage_counts({"usage": json.loads(row.pop("usage_json") or "null")})
        requests.append(row)
    linked = {row["attempt_id"] for row in requests}
    history = []
    missing_history = False
    for attempt in (task or {}).get("attempts", []):
        if (attempt["stage"] != "analyze" or attempt["id"] in linked or attempt["status"] == "reused"
                or attempt["artifact_path"] != f"{edition_date}/analyze/{attempt['attempt_number']}.json"):
            continue
        summary = attempt["summary"] or {}
        if summary.get("verification_only"):
            continue
        usage, consistent = usage_counts(summary)
        if usage:
            history.append({"attempt_number": attempt["attempt_number"], "usage": usage, "consistent": consistent})
        elif summary.get("attempts") != 0:
            missing_history = True
    known = sum(row["consistent"] and all(key in row["usage"] for key in TOTAL_FIELDS) for row in requests)
    historical_issue = published or (task or {}).get("automatic_stage") == "analyze"
    return {"requests": requests, "totals": summarize_usage(requests)[0], "known": known,
            "pending": len(requests) - known,
            "history": history, "history_totals": summarize_usage(history)[0],
            "history_incomplete": bool(history and missing_history),
            "history_unknown": not history and (missing_history or (not requests and historical_issue))}
