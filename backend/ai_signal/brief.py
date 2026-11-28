import json
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo


MAX_ITEMS = {"github": 5, "politics": 3, "technology": 3}
BEIJING = ZoneInfo("Asia/Shanghai")
SECTIONS = {
    "github": "GitHub",
    "politics": "全球时事政治",
    "technology": "全球科技",
}


@dataclass(frozen=True)
class Window:
    start: datetime
    end: datetime

    @classmethod
    def for_date(cls, edition_date: date) -> "Window":
        end = datetime.combine(edition_date, time(8), BEIJING).astimezone(UTC)
        return cls(start=end - timedelta(hours=24), end=end)


def latest_closed(now: datetime) -> date:
    today = now.astimezone(BEIJING).date()
    return today if Window.for_date(today).end <= now else today - timedelta(days=1)


def utc_text(value: datetime) -> str:
    return value.astimezone(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


@dataclass(frozen=True)
class Source:
    name: str
    url: str
    normalized_url: str
    source_time_utc: str | None = None


@dataclass(frozen=True)
class Item:
    section: str
    dedupe_key: str
    title: str
    fact: str
    analysis: str
    unconfirmed: str | None
    audience: str | None
    stars_count: int | None
    sources: list[Source]
    github_group: str | None = None
    in_latest: bool = True
    limitations: str | None = None
    background: str | None = None


def read_fixture(path: Path) -> list[Item]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as error:
        raise ValueError(f"样例 JSON 格式错误（第 {error.lineno} 行，第 {error.colno} 列）") from error

    if not isinstance(data, dict) or not isinstance(data.get("items"), list):
        raise ValueError("样例必须包含 items 数组")

    items = [read_item(raw, f"items[{index}]") for index, raw in enumerate(data["items"])]
    missing = SECTIONS.keys() - {item.section for item in items}
    if missing:
        labels = "、".join(label for section, label in SECTIONS.items() if section in missing)
        raise ValueError(f"样例缺少栏目内容（{labels}）")
    if len({item.dedupe_key for item in items}) != len(items):
        raise ValueError("同一期的 dedupe_key 不得重复")
    if not any(item.in_latest for item in items):
        raise ValueError("最新一期必须包含至少一条简报")
    return items


def required_text(value: object, path: str) -> str:
    if not isinstance(value, str) or not value.strip() or "\x00" in value:
        raise ValueError(f"{path} 必须是非空文本")
    return value.strip()


def optional_text(raw: dict, key: str, path: str) -> str | None:
    value = raw.get(key)
    return required_text(value, f"{path}.{key}") if value is not None else None


def read_item(raw: object, path: str) -> Item:
    if not isinstance(raw, dict):
        raise ValueError(f"{path} 必须是对象")
    section = required_text(raw.get("section"), f"{path}.section")
    if section not in SECTIONS:
        raise ValueError(f"{path}.section 不是有效的栏目")

    github_group = optional_text(raw, "github_group", path)
    if github_group is not None and (section != "github" or github_group not in ("ai", "system")):
        raise ValueError(f"{path}.github_group 仅支持 GitHub 条目的 ai 或 system")
    in_latest = raw.get("in_latest", True)
    if type(in_latest) is not bool:
        raise ValueError(f"{path}.in_latest 必须是布尔值")

    audience = None
    stars_count = None
    if section == "github":
        audience = required_text(raw.get("audience"), f"{path}.audience")
        stars_count = raw.get("stars_count")
        if type(stars_count) is not int or not 0 <= stars_count < 2**63:
            raise ValueError(f"{path}.stars_count 必须是 SQLite 可保存的非负整数")

    raw_sources = raw.get("sources")
    if not isinstance(raw_sources, list) or not raw_sources:
        raise ValueError(f"{path}.sources 必须包含至少一个来源")
    sources = [read_source(source, f"{path}.sources[{index}]") for index, source in enumerate(raw_sources)]
    if len({source.normalized_url for source in sources}) != len(sources):
        raise ValueError(f"{path}.sources 包含重复的来源链接")

    return Item(
        section=section,
        dedupe_key=required_text(raw.get("dedupe_key"), f"{path}.dedupe_key"),
        title=required_text(raw.get("title"), f"{path}.title"),
        fact=required_text(raw.get("fact"), f"{path}.fact"),
        analysis=required_text(raw.get("analysis"), f"{path}.analysis"),
        unconfirmed=optional_text(raw, "unconfirmed", path),
        audience=audience,
        stars_count=stars_count,
        sources=sources,
        github_group=github_group,
        in_latest=in_latest,
        limitations=optional_text(raw, "limitations", path),
        background=optional_text(raw, "background", path),
    )


def read_source(raw: object, path: str) -> Source:
    if not isinstance(raw, dict):
        raise ValueError(f"{path} 必须是对象")
    url = required_text(raw.get("url"), f"{path}.url")
    message = f"{path}.url 必须是带主机名的 HTTP(S) 链接"
    if any(char.isspace() or not char.isprintable() or char == "\\" for char in url):
        raise ValueError(message)

    try:
        parsed = urlsplit(url)
        port = parsed.port
    except ValueError as error:
        raise ValueError(message) from error
    if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username is not None:
        raise ValueError(message)

    host = parsed.netloc.lower()
    if (parsed.scheme, port) in {("http", 80), ("https", 443)}:
        host = host.rsplit(":", 1)[0]
    normalized = parsed._replace(netloc=host, path=parsed.path or "/", fragment="").geturl()
    return Source(name=required_text(raw.get("name"), f"{path}.name"), url=url, normalized_url=normalized)
