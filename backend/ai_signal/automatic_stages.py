from contextlib import nullcontext
from datetime import date

from .analysis_diagnostics import AnalysisError, AnalysisErrorCode, diagnostic_fields, observe_analysis_response
from .collection_diagnostics import collection_record
from .deepseek_usage import record_requests
from .production import validate_candidates
from .stage_summary import analysis_summary, collection_summary, file_sha, section_summary


def stage_error_code(error):
    if isinstance(error, AnalysisError):
        return error.code.value
    return getattr(error, "stage_code", None) or getattr(error, "collection_code", None) or "stage_failed"


def run_automatic_stage(records, token, stage, path, produce):
    task = records.task()
    day = records.edition_date
    attempt = records.start(stage, None, reused_path=path.name if path is not None else None,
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
