import hashlib
import json
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path

from .analysis_diagnostics import BriefValidationError
from .archive import ARCHIVE_SOURCE, archive_hours
from .brief import MAX_ITEMS, SECTIONS, Window, read_source, required_text, utc_text


MAX_INPUT_BYTES = 4 * 1024**2


def read_json(value: str | bytes, label: str) -> dict:
    def distinct_keys(pairs):
        fields = dict(pairs)
        if len(fields) != len(pairs):
            raise ValueError("duplicate field")
        return fields

    def invalid_constant(_value):
        raise ValueError("invalid JSON constant")

    try:
        data = json.loads(value, object_pairs_hook=distinct_keys, parse_constant=invalid_constant)
    except (ValueError, RecursionError) as error:
        raise ValueError(f"{label} JSON 格式无效") from error
    return as_object(data, label)


def as_object(value: object, label: str) -> dict:
    if not isinstance(value, dict):
        raise ValueError(f"{label} 必须是对象")
    return value


def as_sections(value: object, label: str) -> dict:
    sections = as_object(value, label)
    if sections.keys() != SECTIONS.keys():
        raise ValueError(f"{label} 必须包含 GitHub、时事和科技三个栏目")
    return sections


def as_text(value: object, label: str) -> str:
    text = required_text(value, label)
    try:
        text.encode("utf-8")
    except UnicodeError as error:
        raise ValueError(f"{label} 包含无效 Unicode") from error
    return text


def optional_text(value: object, label: str) -> str | None:
    return as_text(value, label) if value is not None else None


def as_id(value: object, label: str) -> str:
    text = as_text(value, label)
    if text != value or not text.isprintable():
        raise ValueError(f"{label} 无效")
    return text


def within_window(value: object, window: Window, label: str) -> str:
    try:
        moment = datetime.fromisoformat(as_text(value, label))
        if moment.utcoffset() is not None and utc_text(moment) == value and window.start <= moment < window.end:
            return value
    except (ValueError, OverflowError):
        pass
    raise ValueError(f"{label} 必须是窗口内的 UTC 时间")


@dataclass(frozen=True)
class AnalysisInput:
    edition_date: str
    window: Window
    candidates: dict[str, dict[str, dict]]

    def edition_fields(self) -> dict[str, str]:
        return {
            "edition_date": self.edition_date,
            "window_start_utc": utc_text(self.window.start),
            "window_end_utc": utc_text(self.window.end),
        }


def healthy_news_sources(status: dict, category: str) -> set[str]:
    rows = status.get("sources")
    if not isinstance(rows, list) or not rows:
        raise ValueError(f"{category} 缺少订阅源状态")
    states = {}
    for row in rows:
        row = as_object(row, f"{category} 订阅源状态")
        source = read_source(row, f"{category} 订阅源状态")
        name = source.name
        state = row.get("status")
        if name in states or state not in ("ok", "failed"):
            raise ValueError(f"{category} 订阅源状态无效")
        states[name] = state
    healthy = {name for name, state in states.items() if state == "ok"}
    if not healthy:
        raise ValueError(f"{category} 整栏订阅源采集失败")
    if (type(status.get("healthy_sources")) is not int or status["healthy_sources"] != len(healthy)
            or type(status.get("failed_sources")) is not int
            or status["failed_sources"] != len(states) - len(healthy)):
        raise ValueError(f"{category} 订阅源状态数量不一致")
    return healthy


def load_analysis_input(path: Path) -> AnalysisInput:
    with path.open("rb") as stream:
        raw = stream.read(MAX_INPUT_BYTES + 1)
    if len(raw) > MAX_INPUT_BYTES:
        raise ValueError("候选输入超过 4 MiB")
    data = read_json(raw.decode("utf-8"), "候选输入")
    edition_date = as_text(data.get("edition_date"), "期次日期")
    try:
        day = date.fromisoformat(edition_date)
        if day.isoformat() != data["edition_date"]:
            raise ValueError("date format")
        window = Window.for_date(day)
    except (ValueError, OverflowError) as error:
        raise ValueError("候选期次日期无效") from error
    edition = AnalysisInput(edition_date, window, {})
    if any(data.get(key) != value for key, value in edition.edition_fields().items()):
        raise ValueError("候选 UTC 窗口与北京时间期次不一致")

    raw_sections = as_sections(data.get("candidates"), "候选")
    statuses = as_sections(data.get("collection_status"), "采集状态")
    used_ids = set()
    for category in SECTIONS:
        rows = raw_sections[category]
        if not isinstance(rows, list):
            raise ValueError(f"{category} 候选必须是数组")
        status = as_object(statuses[category], f"{category} 采集状态")
        healthy = set()
        if category == "github":
            archive = as_object(status.get("archive"), "GitHub 归档状态")
            expected_hours = len(archive_hours(window))
            if any(type(archive.get(key)) is not int or archive[key] != expected_hours
                   for key in ("expected_hours", "validated_hours")):
                raise ValueError("GitHub 归档未完整覆盖期次窗口")
            status = as_object(status.get("metadata"), "GitHub 元数据状态")
        else:
            healthy = healthy_news_sources(status, category)
        if status.get("status") != ("ok" if rows else "empty"):
            raise ValueError(f"{category} 的候选与采集状态不一致")

        candidates = {}
        for position, row in enumerate(rows, 1):
            label = f"{category} 候选第 {position} 项"
            candidate = read_candidate(row, category, label, window, healthy)
            candidate_id = candidate["id"]
            if candidate_id in used_ids:
                raise ValueError(f"{label} 的候选 ID 重复")
            used_ids.add(candidate_id)
            candidates[candidate_id] = candidate
        edition.candidates[category] = candidates
    return edition


def read_candidate(row: object, category: str, label: str, window: Window, healthy: set[str]) -> dict:
    row = as_object(row, label)
    candidate_id = as_id(row.get("id"), f"{label} ID")
    if row.get("category") != category:
        raise ValueError(f"{label} 的类别不符")
    raw_sources = row.get("sources")
    if not isinstance(raw_sources, list) or not raw_sources:
        raise ValueError(f"{label} 缺少来源")
    sources = [
        read_evidence(source, candidate_id, index, category, window, healthy, label)
        for index, source in enumerate(raw_sources, 1)
    ]
    candidate = {
        "id": candidate_id,
        "title": as_text(row.get("title"), f"{label} 标题"),
        "sources": sources,
    }
    if category != "github":
        if row.get("time_utc") != max(source["time_utc"] for source in sources):
            raise ValueError(f"{label} 的时间与来源不一致")
        return candidate

    repo_id = row.get("repo_id")
    stars = row.get("stars_count")
    if type(repo_id) is not int or repo_id <= 0 or candidate_id != f"github:{repo_id}":
        raise ValueError(f"{label} 的仓库 ID 无效")
    if type(stars) is not int or not 0 <= stars < 2**63:
        raise ValueError(f"{label} 的 Stars 数值无效")
    raw_stats = as_object(row.get("stars_source"), f"{label} 的 Stars 来源")
    stats = read_source(raw_stats, f"{label} 的 Stars 来源")
    if stats.name != "GH Archive" or stats.normalized_url != ARCHIVE_SOURCE or (
        raw_stats.get("window_start_utc"), raw_stats.get("window_end_utc")
    ) != (utc_text(window.start), utc_text(window.end)):
        raise ValueError(f"{label} 的 Stars 来源或窗口不符")
    topics = row.get("topics")
    if not isinstance(topics, list):
        raise ValueError(f"{label} 的仓库主题必须是数组")
    candidate.update(
        repo_id=repo_id,
        description=as_text(row.get("description"), f"{label} 仓库简介"),
        language=optional_text(row.get("language"), f"{label} 仓库语言"),
        topics=[as_text(topic, f"{label} 仓库主题") for topic in topics],
        stars_count=stars,
        stars_source={"name": stats.name, "url": stats.url,
                      "window_start_utc": utc_text(window.start), "window_end_utc": utc_text(window.end)},
    )
    return candidate


def read_evidence(raw: object, candidate_id: str, index: int, category: str,
                  window: Window, healthy: set[str], label: str) -> dict:
    label = f"{label} 来源第 {index} 项"
    row = as_object(raw, label)
    source = read_source(row, label)
    evidence = {
        "source_id": f"{candidate_id}#{index}", "candidate_id": candidate_id,
        "name": source.name, "url": source.url,
    }
    if category != "github":
        if source.name not in healthy or row.get("time_field") not in ("published", "updated"):
            raise ValueError(f"{label} 的订阅源或时间依据无效")
        evidence.update(
            title=as_text(row.get("title"), f"{label} 标题"),
            time_utc=within_window(row.get("time_utc"), window, label),
            time_field=row["time_field"],
            summary=optional_text(row.get("summary"), f"{label} 摘要"),
        )
    return evidence


def referenced_ids(row: dict, key: str, label: str) -> list[str]:
    values = row.get(key)
    if not isinstance(values, list) or not values:
        raise ValueError(f"{label} 缺少 {key}")
    ids = [as_id(value, f"{label} {key}") for value in values]
    if len(set(ids)) != len(ids):
        raise ValueError(f"{label} 的 {key} 含重复 ID")
    return ids


def deduplicate_sources(references: list[dict]) -> list[dict]:
    by_url = {}
    for reference in references:
        normalized_url = read_source(reference, "已验证引用").normalized_url
        if normalized_url in by_url:
            by_url[normalized_url].setdefault("additional_references", []).append(reference)
        else:
            by_url[normalized_url] = reference.copy()
    return list(by_url.values())


def assemble_brief(response: dict, edition: AnalysisInput, *,
                   trimmed: dict | None = None) -> tuple[list[dict], dict]:
    try:
        sections = as_sections(response.get("sections"), "模型输出栏目")
    except ValueError as error:
        raise BriefValidationError(str(error), "sections", reason="invalid_sections") from error
    items = []
    states = {}
    trims = {}
    for category in SECTIONS:
        selected, states[category] = assemble_section(
            sections[category], category, edition.candidates[category], trim_over_limit=trimmed is not None,
        )
        if len(selected) > MAX_ITEMS[category]:
            limit = MAX_ITEMS[category]
            trims[category] = {"original": len(selected), "kept": limit}
            selected = selected[:limit]
            states[category]["item_count"] = limit
        items.extend(selected)
    if trimmed is not None:
        trimmed.update(trims)
    return items, states


def assemble_section(raw: object, category: str, candidates: dict[str, dict], *,
                     trim_over_limit: bool) -> tuple[list[dict], dict]:
    rows = raw.get("items") if isinstance(raw, dict) else None
    if not isinstance(rows, list):
        raise BriefValidationError(f"模型输出 {category} 的 items 无效", "content", category, reason="invalid_items")
    if len(rows) > MAX_ITEMS[category] and not trim_over_limit:
        raise BriefValidationError(f"模型输出 {category} 超过条数上限", "content", category,
                                   reason="too_many_items", count=len(rows))
    if not rows:
        try:
            detail = as_text(raw.get("empty_reason"), f"{category} 空栏原因") if candidates else None
        except ValueError as error:
            raise BriefValidationError(str(error), "content", category, reason="invalid_empty_reason") from error
        return [], {"status": "empty", "item_count": 0,
                    "reason": "insufficient_evidence" if candidates else "no_candidates", "detail": detail}
    used_ids: set[str] = set()
    items = [assemble_item(row, category, candidates, used_ids, index) for index, row in enumerate(rows, 1)]
    return items, {"status": "ok", "item_count": len(items), "reason": None, "detail": None}


def assemble_item(raw: object, category: str, candidates: dict[str, dict],
                  used_ids: set[str], index: int) -> dict:
    label = f"模型输出 {category} 第 {index} 条"
    if not isinstance(raw, dict):
        raise BriefValidationError(f"{label} 格式无效", "content", category, item=index, reason="invalid_item")
    row = raw
    try:
        candidate_ids = referenced_ids(row, "candidate_ids", label)
    except ValueError as error:
        raise BriefValidationError(str(error), "candidates", category, item=index,
                                   field="candidate_ids", reason="invalid_ids") from error
    if any(candidate_id not in candidates for candidate_id in candidate_ids):
        raise BriefValidationError(f"{label} 引用了未知或跨栏候选", "candidates", category,
                                   item=index, field="candidate_ids", reason="candidate_outside_section")
    if used_ids.intersection(candidate_ids):
        raise BriefValidationError(f"{label} 重复使用已选候选", "candidates", category,
                                   item=index, field="candidate_ids", reason="candidate_reused")
    if category == "github" and len(candidate_ids) != 1:
        raise BriefValidationError(f"{label} 的 GitHub 条目必须对应一个仓库", "candidates", category,
                                   item=index, field="candidate_ids", reason="invalid_repository_count")
    evidence = {source["source_id"]: source for candidate_id in candidate_ids
                for source in candidates[candidate_id]["sources"]}
    try:
        source_ids = referenced_ids(row, "source_ids", label)
    except ValueError as error:
        raise BriefValidationError(str(error), "sources", category, item=index,
                                   field="source_ids", reason="invalid_ids") from error
    if any(source_id not in evidence for source_id in source_ids):
        raise BriefValidationError(f"{label} 的来源 ID 不属于已选候选", "sources", category,
                                   item=index, field="source_ids", reason="source_outside_candidates")

    fields = {"title": "标题", "fact": "事实", "analysis": "分析", "unconfirmed": "待确认信息"}
    if category == "github":
        fields["audience"] = "适用人群"
    content = {}
    for field, title in fields.items():
        read = optional_text if field == "unconfirmed" else as_text
        try:
            content[field] = read(row.get(field), f"{label} {title}")
        except ValueError as error:
            raise BriefValidationError(str(error), "content", category, item=index, field=field,
                                       reason="invalid_field") from error

    candidate_ids.sort()
    dedupe_key = candidate_ids[0]
    if category != "github":
        stable_ids = json.dumps(candidate_ids, ensure_ascii=True, separators=(",", ":")).encode("ascii")
        dedupe_key = f"{category}:{hashlib.sha256(stable_ids).hexdigest()}"
    item = {
        "section": category,
        "dedupe_key": dedupe_key,
        **content,
        "candidate_ids": candidate_ids,
        "sources": deduplicate_sources([evidence[source_id] for source_id in source_ids]),
    }
    if category == "github":
        original = candidates[candidate_ids[0]]
        item.update(repo_id=original["repo_id"], stars_count=original["stars_count"],
                    stars_source=original["stars_source"])
    used_ids.update(candidate_ids)
    return item
