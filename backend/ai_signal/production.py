import re
from dataclasses import dataclass, replace
from datetime import date
from pathlib import Path

from .analysis import analyze
from .analysis_data import AnalysisInput, as_object, as_sections, assemble_brief, load_analysis_input, read_json, within_window
from .brief import Item, Window, read_item
from .collection import collect
from .github_history import RecentGitHub


AI_TERMS = re.compile(
    r"\b(?:ai|llms?|machine[- ]learning|deep[- ]learning|neural[- ]networks?|language[- ]models?)\b",
    re.IGNORECASE,
)


def read_publication_draft(
    candidates_path: Path, draft_path: Path, edition_date: str,
) -> tuple[list[Item], dict]:
    edition = load_analysis_input(candidates_path)
    draft = read_json(draft_path.read_text(encoding="utf-8"), "本期整理结果")
    if edition.edition_date != edition_date or any(
        draft.get(key) != value for key, value in edition.edition_fields().items()
    ):
        raise ValueError("整理结果与待发布的期次或窗口不一致")

    declared = as_sections(draft.get("section_status"), "整理结果栏目状态")
    model_sections = {
        section: {"items": [], "empty_reason": as_object(status, section).get("detail")}
        for section, status in declared.items()
    }
    if any(type(state.get("item_count")) is not int for state in declared.values()):
        raise ValueError("整理结果的栏目条数必须是整数")
    rows = draft.get("items")
    if not isinstance(rows, list):
        raise ValueError("整理结果缺少条目数组")
    items = []
    for index, row in enumerate(rows):
        label = f"整理结果第 {index + 1} 条"
        item = read_item(row, label)
        raw_sources = row["sources"]
        source_ids = []
        sources = []
        for source, raw in zip(item.sources, raw_sources, strict=True):
            references = raw.get("additional_references", [])
            if not isinstance(references, list):
                raise ValueError(f"{label} 的来源引用无效")
            source_ids.extend(as_object(ref, label).get("source_id") for ref in [raw, *references])
            time_utc = raw.get("time_utc")
            if time_utc is not None:
                time_utc = within_window(time_utc, edition.window, f"{label} 来源时间")
            sources.append(replace(source, source_time_utc=time_utc))
        model_sections[item.section]["items"].append({**row, "source_ids": source_ids})
        items.append(replace(item, sources=sources))

    checked_items, statuses = assemble_brief({"sections": model_sections}, edition)
    if statuses != declared or checked_items != rows:
        raise ValueError("整理结果的栏目状态、条目或来源与采集数据不一致")
    for index, item in enumerate(items):
        if item.section == "github":
            candidate = edition.candidates["github"][rows[index]["candidate_ids"][0]]
            text = " ".join([candidate["description"], *candidate["topics"]])
            items[index] = replace(item, github_group="ai" if AI_TERMS.search(text) else "system")
    return items, statuses


@dataclass(frozen=True)
class PreparedDraft:
    candidates_path: Path
    analysis_path: Path
    items: list[Item]
    section_status: dict


def prepare_draft(edition_date: date, run_file_stage, validate, model_for_request, *, settings) -> PreparedDraft:
    candidates = run_file_stage("collect", lambda path: collect(edition_date, path, settings=settings))
    analysis = run_file_stage("analyze", lambda path: analyze(candidates, path, model=model_for_request(), settings=settings))
    items, states = validate(candidates, analysis, edition_date.isoformat())
    return PreparedDraft(candidates, analysis, items, states)


def validate_candidates(path: Path, edition_date: date) -> AnalysisInput:
    edition = load_analysis_input(path)
    if edition.edition_date != edition_date.isoformat() or edition.window != Window.for_date(edition_date):
        raise ValueError("候选期次或窗口与制作任务不一致")
    return edition


def verified_automatic_artifacts(edition_date: date, directory: Path, history=RecentGitHub()) -> set[str]:
    candidates = directory / "candidates.json"
    try:
        edition = validate_candidates(candidates, edition_date)
    except (OSError, ValueError, OverflowError):
        return set()
    try:
        items, _ = read_publication_draft(candidates, directory / "analysis.json", edition_date.isoformat())
    except (OSError, ValueError, OverflowError):
        if history.includes_candidates(edition):
            return set()
        return {"collect"}
    if history.includes_draft(items):
        return set()
    return {"collect", "analyze"}


def prepare_automatic_draft(edition_date: date, directory: Path, run_stage, *, settings, model: str | None = None,
                            reusable: set[str] | None = None) -> PreparedDraft:
    files = {"collect": directory / "candidates.json", "analyze": directory / "analysis.json"}

    def run_file_stage(stage, produce):
        path = files[stage]
        reuse = path.exists() if reusable is None else stage in reusable
        run_stage(stage, path, None if reuse else lambda: produce(path))
        return path

    def validate(candidates, analysis, date_text):
        return run_stage("validate", None, lambda: read_publication_draft(candidates, analysis, date_text))

    return prepare_draft(edition_date, run_file_stage, validate, lambda: model, settings=settings)
