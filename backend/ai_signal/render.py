import sqlite3
from collections.abc import Sequence
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from jinja2 import Environment, FileSystemLoader, StrictUndefined

from .brand import brand_data_uri
from .brief import SECTIONS


def page_item(item: dict) -> dict:
    sources = [{"name": source["name"], "url": source["url"]} for source in item["sources"]]
    view = {key: item[key] for key in (
        "section", "title", "fact", "analysis", "unconfirmed", "audience", "stars_count",
        "github_group", "limitations", "background",
    )}
    view["sources"] = sources
    view["in_latest"] = bool(item["in_latest"])
    return view


def edition_view(
    edition: sqlite3.Row, items: list[dict], published_at: str | None, section_status: dict | None,
) -> dict:
    beijing = ZoneInfo("Asia/Shanghai")
    start = datetime.fromisoformat(edition["window_start_utc"]).astimezone(beijing)
    end = datetime.fromisoformat(edition["window_end_utc"]).astimezone(beijing)
    view = {
        "date": edition["edition_date"],
        "window_start": start.isoformat(timespec="minutes"),
        "window_end": end.isoformat(timespec="minutes"),
        "items": [page_item(item) for item in items],
    }
    if published_at is not None:
        if section_status is None or section_status.keys() != SECTIONS.keys():
            raise ValueError(f"{edition['edition_date']} 期缺少正式栏目状态")
        view["published_at_local"] = datetime.fromisoformat(published_at).astimezone(beijing).isoformat()
        view["section_status"] = {
            section: {key: state[key] for key in ("status", "reason", "detail")}
            for section, state in section_status.items()
        }
    return view


def render_page(
    edition: sqlite3.Row, items: list[dict], *, published_at: str | None = None,
    section_status: dict | None = None,
    history: Sequence[tuple[sqlite3.Row, list[dict], dict]] = (),
    scheduled_token: str | None = None,
) -> str:
    templates = Environment(
        loader=FileSystemLoader("frontend"),
        autoescape=True,
        undefined=StrictUndefined,
        trim_blocks=True,
        lstrip_blocks=True,
        keep_trailing_newline=True,
    )
    brief = edition_view(edition, items, published_at, section_status)
    if published_at is not None:
        brief["history"] = [
            edition_view(previous, previous_items, previous["published_at_utc"], previous_states)
            for previous, previous_items, previous_states in history
        ]
    return templates.get_template("index.html.j2").render(
        brief=brief, published_at=published_at, brand_data_uri=brand_data_uri, scheduled_token=scheduled_token,
    )
