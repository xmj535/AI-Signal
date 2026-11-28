import hashlib
import json
import unicodedata
from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, datetime
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import unquote_plus, urlsplit

import feedparser

from .brief import Window, read_source, utc_text
from .collection_diagnostics import collection_progress
from .collection_http import Budget, CollectionError
from .feed_http import fetch_feed


NEWS_CATEGORIES = ("politics", "technology")
NEWS_CONFIG = Path("backend/config/news_sources.json")
MAX_FEED_BYTES = 4 * 1024**2
TRACKING_PARAMETERS = {
    "fbclid", "gclid", "dclid", "mc_cid", "mc_eid", "utm_id", "utm_source", "utm_medium",
    "utm_campaign", "utm_term", "utm_content", "utm_source_platform", "utm_creative_format",
    "utm_marketing_tactic",
}


@dataclass(frozen=True)
class FeedSource:
    category: str
    name: str
    url: str
    updated_as_published: bool = False


@dataclass(frozen=True)
class Report:
    title: str
    name: str
    url: str
    canonical_url: str
    time_utc: str
    time_field: str
    summary: str | None


class FeedText(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []

    def handle_data(self, data: str) -> None:
        self.parts.append(data)


def plain_text(value: str) -> str:
    parser = FeedText()
    parser.feed(value)
    parser.close()
    return " ".join(" ".join(parser.parts).split())


def load_sources(path: Path = NEWS_CONFIG) -> list[FeedSource]:
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, list) or any(not isinstance(row, dict) for row in raw):
        raise ValueError("订阅源清单必须是对象数组")
    sources = []
    for index, row in enumerate(raw):
        category = row.get("category")
        fallback = row.get("updated_as_published", False)
        if category not in NEWS_CATEGORIES or type(fallback) is not bool:
            raise ValueError(f"订阅源第 {index + 1} 项的栏目或时间配置无效")
        source = read_source(row, f"订阅源第 {index + 1} 项")
        sources.append(FeedSource(category, source.name, source.url, fallback))
    if {source.category for source in sources} != set(NEWS_CATEGORIES):
        raise ValueError("两类新闻都必须配置订阅源")
    if len({(source.category, source.name) for source in sources}) != len(sources):
        raise ValueError("同栏订阅源名称不得重复")
    return sources


def without_tracking(normalized_url: str) -> str:
    url = urlsplit(normalized_url)
    kept = []
    for param in url.query.split("&"):
        key = unquote_plus(param.partition("=")[0]).casefold()
        if key not in TRACKING_PARAMETERS:
            kept.append(param)
    return url._replace(query="&".join(kept)).geturl()


def decode_feed(body: bytes):
    feed = feedparser.parse(body, resolve_relative_uris=False)
    if not feed.version.startswith(('rss', 'atom')) or (
            feed.bozo and not isinstance(feed.bozo_exception, feedparser.CharacterEncodingOverride)):
        raise CollectionError("RSS/Atom 无法完整解析")
    return feed


def parse_feed(body: bytes, source: FeedSource, window: Window) -> tuple[list[Report], dict]:
    feed = decode_feed(body)
    reports = []
    skipped_time = skipped_fields = outside_window = 0
    for entry in feed.entries:
        time_field = "published"
        if "published" not in entry and source.updated_as_published:
            time_field = "updated"
        parsed_time = entry.get(f"{time_field}_parsed")
        try:
            if parsed_time is None:
                raise ValueError("缺少可用时间")
            moment = datetime(*parsed_time[:6], tzinfo=UTC)
        except (ValueError, TypeError):
            skipped_time += 1
            continue
        if not window.start <= moment < window.end:
            outside_window += 1
            continue
        try:
            title = plain_text(entry.get("title", ""))
            if not title:
                raise ValueError("缺少标题")
            link = read_source({"name": source.name, "url": entry.get("link")}, "新闻来源")
        except ValueError:
            skipped_fields += 1
            continue
        summary = plain_text(entry.get("summary", ""))[:3000] or None
        reports.append(Report(title, source.name, link.url, without_tracking(link.normalized_url),
                              utc_text(moment), time_field, summary))
    entry_count = len(feed.entries)
    if entry_count and skipped_time == entry_count:
        raise CollectionError(f"订阅源中 {entry_count} 个条目的时间均缺失或无法解析")
    return reports, {
        "status": "ok",
        "entries": entry_count,
        "in_window": len(reports),
        "outside_window": outside_window,
        "skipped_time": skipped_time,
        "skipped_fields": skipped_fields,
    }


def title_key(title: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", title).casefold().split())


def merge_reports(category: str, reports: list[Report]) -> list[dict]:
    # Union by either key also merges chains linked through two different aliases.
    parents = list(range(len(reports)))
    aliases: dict[tuple[str, str], int] = {}

    def root(index: int) -> int:
        while parents[index] != index:
            parents[index] = parents[parents[index]]
            index = parents[index]
        return index

    for index, report in enumerate(reports):
        for key in (("url", report.canonical_url), ("title", title_key(report.title))):
            previous = aliases.setdefault(key, index)
            parents[root(index)] = root(previous)

    clusters = defaultdict(set)
    for index, report in enumerate(reports):
        clusters[root(index)].add(report)

    candidates = []
    for group in clusters.values():
        ordered = sorted(
            group, key=lambda report: (report.name, report.url, report.title, report.time_field, report.summary or "")
        )
        ordered.sort(key=lambda report: report.time_utc, reverse=True)
        representative = ordered[0]
        canonical = min(report.canonical_url for report in ordered)
        digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
        candidates.append({
            "id": f"{category}:{digest}",
            "category": category,
            "title": representative.title,
            "time_utc": representative.time_utc,
            "sources": [
                {
                    "name": report.name, "url": report.url, "title": report.title,
                    "time_utc": report.time_utc, "time_field": report.time_field, "summary": report.summary,
                }
                for report in ordered
            ],
        })
    candidates.sort(key=lambda candidate: candidate["id"])
    candidates.sort(key=lambda candidate: candidate["time_utc"], reverse=True)
    return candidates


def collect_news(
    sources: list[FeedSource], window: Window, budget: Budget, *, fetcher=fetch_feed
) -> tuple[dict[str, list[dict]], dict]:
    sections = {}
    statuses = {}
    processed = failed = 0
    collection_progress(total=len(sources), processed=processed, failed=failed)
    for category in NEWS_CATEGORIES:
        reports = []
        source_status = []
        for source in (source for source in sources if source.category == category):
            identity = {"name": source.name, "url": source.url}
            try:
                status, _, body = fetcher(source.url, budget, max_bytes=MAX_FEED_BYTES)
                if status != 200:
                    raise CollectionError(f"HTTP {status}")
                found, statistics = parse_feed(body, source, window)
            except CollectionError as error:
                if error.collection_code == "collection_budget":
                    raise
                failed += 1
                source_status.append({**identity, "status": "failed", "error": str(error)})
            else:
                reports.extend(found)
                source_status.append({**identity, **statistics})
            processed += 1
            collection_progress(processed=processed, failed=failed, category=category)
        healthy = sum(source["status"] == "ok" for source in source_status)
        if not healthy:
            errors = "; ".join(f'{source["name"]}（{source["error"]}）' for source in source_status)
            raise CollectionError(f"新闻 {category} 整栏来源采集失败：{errors}", code="rss_unavailable")
        sections[category] = merge_reports(category, reports)
        statuses[category] = {
            "status": "ok" if sections[category] else "empty",
            "healthy_sources": healthy,
            "failed_sources": len(source_status) - healthy,
            "sources": source_status,
        }
    return sections, statuses
