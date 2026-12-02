import hashlib
import json
from collections import defaultdict
from dataclasses import asdict
from datetime import UTC, date, datetime

from .analysis_diagnostics import USAGE_FIELDS, diagnostic_fields
from .brief import BEIJING, SECTIONS, Window, latest_closed, read_source, utc_text
from .collection_diagnostics import COLLECTION_ERRORS
from .deepseek_usage import summarize_usage
from .model_selection import InvalidModelConfiguration
from .render import page_item


STAGE_LABELS = {"collect": "采集与筛选", "analyze": "AI 整理", "validate": "草稿校验"}
ISSUE_FILTERS = {
    "all": ("全部", "全部期次"),
    "ready": ("待审", "待审草稿"),
    "running": ("处理中", "处理中期次"),
    "published": ("已发布", "已发布期次"),
    "failed": ("失败", "失败期次"),
}
ISSUE_BUCKETS = {
    "ready_for_review": "ready", "restored_publish": "ready",
    "queued": "running", "running": "running", "waiting_publish": "running", "publishing": "running",
    "published": "published",
    "failed": "failed", "interrupted": "failed", "publish_failed": "failed",
}
STATUS_LABELS = {
    "queued": "排队中", "running": "执行中", "ready_for_review": "待审", "failed": "失败",
    "interrupted": "中断", "published": "已发布", "missing": "暂无任务",
    "success": "完成", "reused": "已复用",
    "waiting_publish": "等待发布", "publishing": "发布中", "publish_failed": "发布失败",
    "restored_production": "制作待确认", "restored_publish": "发布待确认",
}
ERROR_LABELS = {
    **COLLECTION_ERRORS,
    "deepseek_credential_storage": "DeepSeek 凭据存储不可读。请检查模型设置。",
    "deepseek_missing_key": "缺少 DeepSeek API Key。请在模型设置中填写后重试。",
    "deepseek_auth_failed": "DeepSeek 鉴权失败。请在模型设置中更换并测试 API Key 后重试。",
    "deepseek_insufficient_balance": "DeepSeek 余额不足。补足余额后重试。",
    "deepseek_temporary_failure": "DeepSeek 暂时无法完成请求。检查网络或稍后重试。",
    "analysis_invalid_response": "模型响应无法解析。请查看本次整理的结束原因。",
    "analysis_validation_failed": "模型输出未通过内容或来源校验。请查看本次整理的校验类别。",
    "analysis_output_write_failed": "整理结果写入失败。请检查私有运行目录的权限、占用或磁盘空间。",
    "analysis_artifact_invalid": "整理产物复核失败。请查看阶段记录并重试。",
    "analysis_request_record_failed": "无法保存 AI 请求记录。该次请求未发出，请检查数据库后重试。",
    "incomplete_attempt": "执行已中断，无法确认结果。请显式重试。",
    "draft_validation_failed": "未能完成草稿复核。请核对草稿产物与私有运行目录后重试。",
    "artifact_invalid": "已有产物无法核对。重试会重新检查可复用的产物。",
    "edition_unavailable": "该期已不是可制作的期次。可继续查看已有记录。",
    "stage_failed": "本阶段执行失败。请核对配置或输入后重试。",
    "approval_invalid": "获批草稿已失效，请重新预览并确认发布。",
    "prepared_conflict": "同日数据库准备稿与获批草稿不一致。两份资料已保留。",
    "github_recent_conflict": "GitHub 入选项目已在近期刊出。请重新制作并审批新版本。",
    "publish_failed": "发布未完成。请核对失败阶段后重试。",
    "backup_failed": "已发布，备份待补。可重试备份。",
    "publication_reconcile": "首页已换页，发布时间或备份待补记。",
    "automatic_failed": "自动发布未完成，请查看 CLI 诊断并重跑同一期 publish。",
    "automatic_interrupted": "自动发布已中断，可从 CLI 重跑同一期。",
    InvalidModelConfiguration.code: "DEEPSEEK_MODEL 配置无效。请修正配置或在工作台保存默认模型，再重跑同一期 publish。",
}
PUBLISH_STAGE_LABELS = {
    "check": "核对期次", "approval": "复核获批草稿", "match_prepared": "核对同日准备稿",
    "github_history": "复核近期 GitHub 项目",
    "backup_previous": "备份上一期", "prepare": "读取待发布内容", "store": "存储简报",
    "render": "渲染首页", "replace": "替换首页", "mark_published": "写入发布时间",
    "record_publication": "更新发布状态", "backup": "备份本期",
}
EMPTY_LABELS = {"no_candidates": "窗口内无候选", "insufficient_evidence": "证据不足"}
FINISH_LABELS = {
    "stop": "自然停止", "length": "输出截断", "content_filter": "内容过滤",
    "tool_calls": "工具调用", "insufficient_system_resource": "服务资源不足",
}
VALIDATION_LABELS = {"sections": "栏目结构", "content": "条目内容", "candidates": "候选归属", "sources": "来源引用"}

SCHEDULE_STATUSES = {
    "waiting": ("queued", "等待领取"), "claimed": ("queued", "已领取"),
    "skipped": ("missing", "已跳过"), "expired": ("missing", "已过期"),
    "restored": ("restored_production", "等待确认恢复"),
}
SCHEDULE_REASONS = {
    "manual_task": "同期已由人工处理，沿用草稿与人工审批。",
    "automatic_task": "同期已有 CLI 自动任务。",
    "already_scheduled": "同期已有定时触发领取。",
    "edition_deleted": "对应期次已删除，原定时触发不会补跑。",
    "already_published": "该期已正式发布。",
    "newer_published": "已有更新期次正式发布。",
    "day_elapsed": "已跨过计划当天，触发过期。",
    "schedule_changed": "计划已调整或停用。",
    "snapshot_paused": "快照恢复时暂停了原动作。",
    "publication_unverified": "暂时无法核对正式首页与数据库。",
    "ownership_changed": "期次归属已变化。",
    "backup_failed": "已发布，备份待补。",
    InvalidModelConfiguration.code: "模型配置无效，请修正后重试制作。",
}


def schedule_status(status: str) -> tuple[str, str]:
    return SCHEDULE_STATUSES.get(status) or (status, STATUS_LABELS.get(status, status))


def schedule_reason(reason: str) -> str:
    return SCHEDULE_REASONS.get(reason) or ERROR_LABELS.get(reason, "请查看期次详情核对执行记录。")


def window_view(day: date) -> dict:
    window = Window.for_date(day)
    return {"start": utc_text(window.start), "end": utc_text(window.end)}


def window_text(window: dict) -> str:
    return f"北京时间 {display_time(window['start'])} — {display_time(window['end'])}"


def stage_progress(issue: dict, stage: str) -> dict:
    attempt = issue["latest"].get(stage)
    current = issue["stage"]
    if (issue["initiated_by"] == "automatic" and issue["status"] in ("running", "failed", "interrupted")
            and current in STAGE_LABELS and tuple(STAGE_LABELS).index(stage) > tuple(STAGE_LABELS).index(current)):
        attempt = None
    status = attempt["status"] if attempt else "missing"
    if not attempt and issue["initiated_by"] == "automatic":
        if current in STAGE_LABELS and issue["status"] in ("running", "failed", "interrupted"):
            order = tuple(STAGE_LABELS)
            if stage == current:
                status = issue["status"]
            elif order.index(stage) < order.index(current):
                status = "success"
    if stage == "validate":
        current = issue["validation"]["state"]
        if current in ("waiting", "not_entered"):
            label = "等待校验" if current == "waiting" else "本次未进入校验"
            return {"attempt": None, "status": "missing", "kind": "idle", "label": label}
        if current in ("failed", "interrupted") and status != current:
            attempt, status = None, current
    if stage == "validate" and status in ("success", "reused"):
        return {"attempt": attempt, "status": status, "kind": "done", "label": "校验通过"}
    kind = {"success": "done", "reused": "done", "running": "active",
            "failed": "failed", "interrupted": "failed"}.get(status, "idle")
    label = {"running": "进行中", "missing": "暂无阶段记录" if issue["published_at"] else "待执行"}.get(
        status, STATUS_LABELS[status]
    )
    if stage == "validate" and status == "failed":
        label = "校验失败"
    return {"attempt": attempt, "status": status, "kind": kind, "label": label}


def display_time(value: str | None, *, seconds: bool = False) -> str:
    if value is None:
        return "暂无记录"
    pattern = "%Y-%m-%d %H:%M:%S" if seconds else "%Y-%m-%d %H:%M"
    return datetime.fromisoformat(value).astimezone(BEIJING).strftime(pattern)


def elapsed(start: str, end: str | None = None) -> str:
    started = datetime.fromisoformat(start)
    finished = datetime.fromisoformat(end) if end else datetime.now(UTC)
    seconds = max(0, int((finished - started).total_seconds()))
    minutes, remainder = divmod(seconds, 60)
    return f"{minutes} 分 {remainder} 秒" if minutes else f"{remainder} 秒"


def error_code(value: str | None) -> str | None:
    return (value if value in ERROR_LABELS else "stage_failed") if value else None


def analysis_view(summary: dict | None) -> dict | None:
    if summary is None:
        return None
    safe = diagnostic_fields(summary)
    sections = summary.get("sections") if isinstance(summary, dict) else None
    if isinstance(sections, dict):
        safe["sections"] = {}
        for name in SECTIONS:
            section = sections.get(name)
            if (isinstance(section, dict) and section.get("status") in ("ok", "empty")
                    and type(section.get("item_count")) is int and section["item_count"] >= 0):
                reason = section.get("reason")
                safe["sections"][name] = {
                    "status": section["status"], "item_count": section["item_count"],
                    "reason": reason if isinstance(reason, str) and reason in EMPTY_LABELS else None,
                }
    return safe


def issue_status(task, published_at, approval_status=None, approval_held=False) -> str:
    if published_at:
        return "published"
    if task["restore_hold"]:
        return "restored_production"
    if automatic := task["automatic_status"]:
        return "interrupted" if automatic == "published" else automatic
    status = task["status"] or "missing"
    if task["pending_action"] and status != "running":
        return "queued"
    if status == "ready_for_review":
        if approval_held:
            return "restored_publish"
        return {"queued": "waiting_publish", "running": "publishing",
                "failed": "publish_failed"}.get(approval_status, status)
    return status


def issue_row(edition: str, task: dict, published_at: str | None, approval_status=None, approval_held=False) -> dict:
    version = task.get("draft_version") or 0
    status = issue_status(task, published_at, approval_status, approval_held)
    stage = task.get("current_stage")
    if published_at:
        stage = None
    elif task["automatic_status"]:
        stage = task.get("automatic_stage")
        if stage not in STAGE_LABELS:
            stage = "publish"
    elif task["pending_action"] and task["status"] != "running":
        stage = None
    elif status in ("waiting_publish", "publishing", "publish_failed", "restored_publish"):
        stage = "publish"
    return {
        "date": edition, "status": status, "stage": stage, "initiated_by": task.get("initiated_by"),
        "updated": task.get("updated_at_utc"), "published_at": published_at, "version": version,
    }


def selection_stats(task, metrics, official_counts):
    candidates = (metrics.get("collect") or {}).get("sections") or {}
    selected = (metrics.get("analyze") or {}).get("sections") or {}
    if official_counts is not None:
        picked = official_counts
    else:
        if task.get("initiated_by") == "automatic":
            active = task.get("active_artifacts", {}).get("validate")
            attempts = task.get("attempts", [])
            current = (active and attempts and active["id"] == attempts[-1]["id"]
                       and active["status"] in ("success", "reused") and not task["restore_hold"]
                       and task.get("automatic_stage") not in ("check", "prepare", "collect", "analyze"))
            selected = ((metrics.get("validate") or {}).get("sections") or {}) if current else {}
        picked = {section: summary.get("item_count") for section, summary in selected.items()}

    def count(value):
        return value if type(value) is int and value >= 0 else None

    rows = {key: {"selected": count(picked.get(key)), "candidates": count(candidates.get(key, {}).get("candidate_count"))}
            for key in SECTIONS}
    totals = {}
    for field in ("selected", "candidates"):
        values = [row[field] for row in rows.values()]
        totals[field] = None if None in values else sum(values)
    return {"sections": rows, "totals": totals}


def issue_view(day: date, task: dict | None, published_at: str | None, approval=None, *, usage=None,
               official_counts=None) -> dict:
    task = task or dict.fromkeys(("status", "restore_hold", "automatic_status", "pending_action"))
    requests_by_attempt = defaultdict(list)
    for request in (usage or {}).get("requests", []):
        if request["attempt_id"] is not None:
            requests_by_attempt[request["attempt_id"]].append(request)
    raw_attempts = task.get("attempts", [])
    attempts = [
        {
            "number": attempt["attempt_number"], "stage": attempt["stage"], "status": attempt["status"],
            "started": attempt["started_at_utc"], "finished": attempt["finished_at_utc"],
            "error": error_code(attempt["error"]),
            "summary": analysis_view(attempt["summary"]) if attempt["stage"] == "analyze" else attempt["summary"],
        }
        for attempt in raw_attempts
    ]
    for raw, attempt in zip(raw_attempts, attempts, strict=True):
        if raw.get("scheduled_version") is not None:
            attempt["scheduled_version"] = raw["scheduled_version"]
        requests = requests_by_attempt.get(raw["id"])
        if requests and attempt["stage"] == "analyze" and attempt["status"] != "reused":
            totals, incomplete = summarize_usage(requests, USAGE_FIELDS)
            attempt["request_usage"] = {"totals": totals, "incomplete": incomplete, "count": len(requests)}
            if requests[0]["model"]:
                attempt["summary"] = {"model": requests[0]["model"], **(attempt["summary"] or {})}
    latest = {attempt["stage"]: attempt for attempt in attempts}
    metrics = {stage: attempt["summary"] for stage, attempt in task.get("active_artifacts", {}).items()}
    if "analyze" in metrics:
        metrics["analyze"] = analysis_view(metrics["analyze"])
    if approval is not None and approval["version"] != task.get("draft_version"):
        approval = None
    row = issue_row(day.isoformat(), task, published_at,
                    approval["status"] if approval else None, approval["restore_hold"] if approval else False)
    automatic = task["automatic_status"]
    pending = None if published_at or automatic or task["restore_hold"] else task["pending_action"]
    error = None
    if not published_at and not task["restore_hold"]:
        if automatic and row["status"] != "running":
            error = error_code(task.get("error") or f"automatic_{row['status']}")
        elif not automatic and (not pending or task["status"] == "running"):
            error = error_code(task.get("error"))
    status, stage = row["status"], row["stage"]
    if pending and task.get("action_claimed"):
        # The worker commits the stage result before clearing the accepted action.
        status, stage = task["status"], task["current_stage"]
    validation_state = None
    if status == "queued" or (status == "running" and stage in ("collect", "analyze")):
        validation_state = "waiting"
    elif status in ("failed", "interrupted"):
        validation_state = status if stage == "validate" else "not_entered" if stage in ("collect", "analyze") else None
    validation = (metrics.get("validate") or {}) if validation_state is None else {}
    previous_validation = next((attempt["summary"] for attempt in reversed(attempts)
                                if attempt["stage"] == "validate" and attempt["status"] == "success"), None) or {}
    result = {
        **row, "window": window_view(day), "error": error, "pending": pending,
        "attempts": attempts, "latest": latest, "metrics": metrics,
        "selection": selection_stats(task, metrics, official_counts),
        "automatic_backup": task.get("automatic_backup") if published_at else None,
        "restored": bool(task["restore_hold"]),
        "validation": {"version": row["version"] or None, "sections": validation.get("sections", validation),
                       "state": validation_state,
                       "previous_sections": previous_validation.get("sections", previous_validation) if not validation else {}},
        "previous_draft": bool(row["version"] and row["status"] in ("failed", "interrupted") and not pending),
    }
    receipt = None
    if approval is not None:
        receipt = {key: approval[key] for key in (
            "version", "approved_at_utc", "status", "started_at_utc", "finished_at_utc",
            "backup_status", "failure_stage",
        )}
        receipt["error"] = error_code(approval["error"])
        receipt["restored"] = bool(approval["restore_hold"])
        if published_at and receipt["backup_status"] is None:
            receipt["backup_status"] = "queued"
    result["publication"] = receipt
    result["ai_usage"] = usage
    result["revision"] = hashlib.sha256(json.dumps(result, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
    return result


def content_view(items, states: dict) -> list[dict]:
    sections = {key: [] for key in SECTIONS}
    for item in items:
        record = item if isinstance(item, dict) else asdict(item)
        originals = [dict(source) for source in record["sources"]]
        checked = {**record, "sources": [asdict(read_source(source, "简报来源")) for source in originals]}
        view = page_item(checked)
        for source, original in zip(view["sources"], originals, strict=True):
            source["time"] = original.get("source_time_utc")
        sections[view["section"]].append(view)
    return [
        {"name": label, "key": key, "entries": sections[key], "state": states.get(key)}
        for key, label in SECTIONS.items()
    ]

CONFIG_CATEGORIES = {"politics": "全球时事政治", "technology": "全球科技"}
CONFIG_FEED_LABELS = {
    None: ("未检查", ""), "checking": ("检查中", "info"),
    "ok": ("订阅正常", "ok"), "empty": ("有效订阅无条目", "warn"),
    "format": ("格式无效", "bad"), "unavailable": ("连接失败", "bad"),
}
CONFIG_PROBE_LABELS = {
    None: ("未检查", ""), "ok": ("连接正常", "ok"),
    "auth": ("认证失败", "bad"), "rate_limit": ("服务限流", "warn"),
    "unavailable": ("连接失败", "bad"), "invalid_response": ("服务响应无效", "bad"),
    "credential_storage": ("存储不可读", "bad"),
}
