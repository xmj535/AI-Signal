import re
from contextlib import nullcontext
from datetime import date
from pathlib import Path

from .analysis_diagnostics import AnalysisError, AnalysisErrorCode, diagnostic_fields, observe_analysis_response
from .collection_diagnostics import collection_record
from .collection_settings import identity
from .deepseek_usage import record_requests
from .production import validate_candidates
from .stage_summary import analysis_summary, collection_summary, file_sha, section_summary
from .storage import latest_issue_deletion


def owned_automatic_directory(db, db_name, day):
    instance = identity(db)
    if not re.fullmatch(r"[0-9a-f]{32}", instance):
        raise ValueError("制作库标识无效")
    return Path("automatic") / db_name / instance / day


def automatic_directory(db, db_path, day):
    """Keep existing legacy attempts readable while isolating new work by database."""
    if not latest_issue_deletion(db, day) and db.execute(
        """SELECT 1 FROM production_attempts WHERE edition_date = ?
           AND artifact_path IN ('candidates.json', 'analysis.json') LIMIT 1""",
        (day,),
    ).fetchone():
        return db_path.parent / "editions" / day
    return db_path.parent / owned_automatic_directory(db, db_path.name, day)


def stage_error_code(error):
    if isinstance(error, AnalysisError):
        return error.code.value
    return getattr(error, "stage_code", None) or getattr(error, "collection_code", None) or "stage_failed"


def run_automatic_stage(records, token, stage, path, produce, *, private):
    task = records.task()
    day = records.edition_date
    artifact = path.relative_to(private) if path is not None else None
    if artifact is not None and artifact.parts[0] == "editions":
        artifact = Path(artifact.name)
    attempt = records.start(stage, None, reused_path=artifact.as_posix() if artifact is not None else None,
                            automatic=True, publication_token=token)
    summary = {}
    reused = produce is None
    ledger = nullcontext()
    observer = nullcontext()
    if stage == "collect" and not reused:
        observer = collection_record(records, attempt, summary)
    if stage == "analyze":
        summary.update(diagnostic_fields({"model": task["requested_model"]}))
        if not reused:
            ledger = record_requests(records.db, day, "automatic", attempt["id"])
            observer = observe_analysis_response(lambda data: records.note_analysis_response(attempt["id"], data))
    produced = False
    try:
        with ledger, observer:
            result = produce() if produce else None
        produced = True
        if stage == "collect":
            summary.update(collection_summary(path, validate_candidates(path, date.fromisoformat(day))))
        elif stage == "analyze":
            # The next stage independently verifies the exact output and its citations.
            summary.update(analysis_summary(path))
            summary.update(diagnostic_fields(result))
        else:
            summary["sections"] = section_summary(result[1])
        digest = file_sha(path) if path is not None else None
    except (OSError, ValueError, OverflowError) as error:
        code = stage_error_code(error)
        if stage == "validate":
            code = "draft_validation_failed"
        if stage == "analyze" and produced:
            code = AnalysisErrorCode.ARTIFACT_INVALID.value
        if isinstance(error, AnalysisError):
            summary.update(diagnostic_fields(error.summary))
        records.fail_automatic_stage(attempt, code, summary)
        error.stage_code = code
        raise
    records.succeed(attempt, digest, summary, automatic=True, reused=reused)
    return result
