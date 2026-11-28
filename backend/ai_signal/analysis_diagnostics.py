import re
import sqlite3
from collections.abc import Callable
from contextlib import contextmanager
from contextvars import ContextVar
from enum import StrEnum

from .brief import MAX_ITEMS, SECTIONS


MODEL_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,95}")
FINISH_REASONS = ("stop", "length", "content_filter", "tool_calls", "insufficient_system_resource")
USAGE_FIELDS = (
    "prompt_tokens", "completion_tokens", "total_tokens",
    "prompt_cache_hit_tokens", "prompt_cache_miss_tokens",
)
_response_observer: ContextVar[Callable[[dict], None] | None] = ContextVar("analysis_response_observer", default=None)


class AnalysisErrorCode(StrEnum):
    INVALID_RESPONSE = "analysis_invalid_response"
    VALIDATION_FAILED = "analysis_validation_failed"
    OUTPUT_WRITE_FAILED = "analysis_output_write_failed"
    ARTIFACT_INVALID = "analysis_artifact_invalid"
    REQUEST_RECORD_FAILED = "analysis_request_record_failed"
    UNKNOWN = "stage_failed"


class AnalysisError(ValueError):
    def __init__(self, code: StrEnum, message: str):
        super().__init__(message)
        self.code = code
        self.summary = {}


VALIDATION_REASONS = {
    "invalid_sections": "栏目缺失或格式无效",
    "invalid_items": "条目列表格式无效",
    "too_many_items": "栏目超过条数上限",
    "invalid_empty_reason": "缺少有效的空栏原因",
    "invalid_item": "条目格式无效",
    "invalid_field": "字段缺失或格式无效",
    "invalid_ids": "引用 ID 缺失、重复或格式无效",
    "candidate_outside_section": "候选不存在或不属于该栏目",
    "candidate_reused": "同栏候选已被其他条目使用",
    "invalid_repository_count": "GitHub 条目须对应一个仓库",
    "source_outside_candidates": "来源不属于该条已选候选",
}
VALIDATION_FIELDS = {"title", "fact", "analysis", "unconfirmed", "audience", "candidate_ids", "source_ids"}


class BriefValidationError(ValueError):
    def __init__(self, message: str, check: str, section: str | None = None, *,
                 reason: str | None = None, item: int | None = None, field: str | None = None,
                 count: int | None = None):
        super().__init__(message)
        self.diagnostics = {
            "validation_check": check, "validation_section": section, "validation_reason": reason,
            "validation_item": item, "validation_field": field, "validation_count": count,
        }



@contextmanager
def observe_analysis_response(save: Callable[[dict], None]):
    token = _response_observer.set(save)
    try:
        yield
    finally:
        _response_observer.reset(token)


def record_analysis_response(data: dict) -> None:
    observer = _response_observer.get()
    if observer is not None:
        summary = diagnostic_fields(data)
        try:
            observer(summary)
        except sqlite3.OperationalError:
            # The final attempt write uses the diagnostics still held by analyze().
            pass


def response_usage(envelope: dict) -> dict[str, int] | None:
    raw = envelope.get("usage")
    if not isinstance(raw, dict):
        return None
    usage = {key: raw[key] for key in USAGE_FIELDS if type(raw.get(key)) is int and raw[key] >= 0}
    return usage or None


def diagnostic_fields(data: object) -> dict:
    """Use the same allowlist for persisted diagnostics and historical display."""
    if not isinstance(data, dict):
        return {}
    fields = {}
    model = data.get("model")
    if isinstance(model, str) and MODEL_PATTERN.fullmatch(model):
        fields["model"] = model
    if "usage" in data:
        fields["usage"] = response_usage(data)
    attempts = data.get("attempts")
    if type(attempts) is int and attempts >= 0:
        fields["attempts"] = attempts
    elapsed = data.get("elapsed_seconds")
    if type(elapsed) in (int, float) and 0 <= elapsed < float("inf"):
        fields["elapsed_seconds"] = elapsed
    finish_reason = data.get("finish_reason")
    if finish_reason in FINISH_REASONS:
        fields["finish_reason"] = finish_reason
    check = data.get("validation_check")
    if check in ("sections", "content", "candidates", "sources"):
        fields["validation_check"] = check
    section = data.get("validation_section")
    if isinstance(section, str) and section in SECTIONS:
        fields["validation_section"] = section
    reason = data.get("validation_reason")
    if isinstance(reason, str) and reason in VALIDATION_REASONS:
        fields["validation_reason"] = reason
    field = data.get("validation_field")
    if isinstance(field, str) and field in VALIDATION_FIELDS:
        fields["validation_field"] = field
    for key in ("validation_item", "validation_count"):
        value = data.get(key)
        if type(value) is int and 0 < value < 2**31:
            fields[key] = value
    trimmed = data.get("trimmed_sections")
    if isinstance(trimmed, dict):
        sections = {}
        for name in SECTIONS:
            counts = trimmed.get(name)
            if isinstance(counts, dict):
                original, kept = counts.get("original"), counts.get("kept")
                if type(original) is int and type(kept) is int and kept == MAX_ITEMS[name] < original < 2**31:
                    sections[name] = {"original": original, "kept": kept}
        if sections:
            fields["trimmed_sections"] = sections
    if data.get("verification_only") is True:
        fields["verification_only"] = True
    return fields
