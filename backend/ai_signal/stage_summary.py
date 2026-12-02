import hashlib
import re
from pathlib import Path

from .analysis_data import read_json
from .analysis_diagnostics import diagnostic_fields


def file_sha(path: Path) -> str:
    with path.open("rb") as artifact:
        return hashlib.file_digest(artifact, "sha256").hexdigest()


def count_fields(data: dict, keys: tuple[str, ...]) -> dict:
    return {key: data[key] for key in keys if type(data.get(key)) is int and data[key] >= 0}


def collection_summary(path: Path, edition) -> dict:
    statuses = read_json(path.read_bytes(), "候选产物")["collection_status"]
    github = statuses["github"]
    sections = {name: {"candidate_count": len(rows)} for name, rows in edition.candidates.items()}
    sections["github"].update(
        archive=count_fields(github["archive"], (
            "expected_hours", "validated_hours", "downloaded_bytes", "unique_star_events",
        )),
        metadata_status=github["metadata"]["status"],
    )
    dedup = github.get("dedup")
    if isinstance(dedup, dict) and type(dedup.get("version")) is int and dedup["version"] == 1:
        counts = count_fields(dedup, ("excluded_id", "excluded_link", "rest_requests", "candidate_count", "unscanned"))
        days = dedup.get("editions")
        result = dedup.get("result")
        if (len(counts) == 5 and isinstance(days, list) and len(days) <= 3
                and all(isinstance(day, str) and re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", day) for day in days)
                and result in ("all_recent", "insufficient", "filled")):
            sections["github"]["dedup"] = {"version": 1, "editions": days, "result": result, **counts}
    for name in ("politics", "technology"):
        sections[name].update(count_fields(statuses[name], ("healthy_sources", "failed_sources")))
    return {"sections": sections}


def section_summary(states: dict) -> dict:
    return {name: {key: state[key] for key in ("status", "item_count", "reason")}
            for name, state in states.items()}


def analysis_summary(path: Path, states: dict | None = None) -> dict:
    data = read_json(path.read_bytes(), "整理产物")
    summary = diagnostic_fields(data)
    if states is not None:
        summary["sections"] = section_summary(states)
    return summary
