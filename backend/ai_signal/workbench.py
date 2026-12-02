from contextlib import nullcontext
from datetime import UTC, date, datetime
from pathlib import Path
from secrets import compare_digest, token_urlsafe
from threading import Event, Thread

from flask import Flask, abort, flash, g, jsonify, redirect, render_template, request, session, url_for
from itsdangerous import BadSignature, URLSafeSerializer
from werkzeug.exceptions import NotFound

from .analysis_diagnostics import VALIDATION_REASONS
from .approvals import ApprovalRecords
from .brand import brand_version
from .brief import Window, utc_text
from .collection_diagnostics import SOURCE_LABELS
from .deepseek_usage import edition_usage
from .draft_workflow import ActionConflict, DraftWorkflow
from .issue_deletion import DeletionConflict, deletion_state
from .model_selection import MODELS, InvalidModelConfiguration, default_model
from .publication_files import PublicationBusy
from .scheduled_execution import ScheduledExecution
from .storage import latest_issue_deletion, pending_deletion_cleanups, pending_public_deletion, read_edition, read_section_status
from .task_records import TaskRecords
from .workbench_settings import register_config_settings
from .workbench_views import (
    BEIJING, EMPTY_LABELS, ERROR_LABELS, FINISH_LABELS, ISSUE_BUCKETS, ISSUE_FILTERS,
    PUBLISH_STAGE_LABELS, SECTIONS, STAGE_LABELS, STATUS_LABELS, VALIDATION_LABELS,
    content_view, display_time, elapsed, issue_row, issue_status, issue_view, latest_closed, stage_progress, window_text,
    schedule_reason, schedule_status,
)


UI_ROOT = Path(__file__).resolve().parents[2] / "frontend" / "workbench"
WORKSPACE_DAYS = """
    WITH days AS (
        SELECT edition_date FROM production_tasks UNION
        SELECT edition_date FROM editions WHERE published_at_utc IS NOT NULL OR edition_date = :current
    )
"""
WORKSPACE_JOINS = """
    FROM days LEFT JOIN production_tasks AS task USING (edition_date)
    LEFT JOIN editions USING (edition_date)
    LEFT JOIN publication_approvals AS approval ON approval.edition_date = days.edition_date
        AND approval.version = task.draft_version
        AND approval.version = (
            SELECT MAX(version) FROM publication_approvals WHERE edition_date = days.edition_date
        )
"""


class WorkbenchWorker:
    def __init__(self, workflow: DraftWorkflow, logger, schedule: ScheduledExecution):
        self.workflow = workflow
        self.logger = logger
        self.schedule = schedule
        self.wake = Event()
        self.stop = Event()
        self.thread = Thread(target=self._run, name="ai-signal-production", daemon=True)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *_):
        self.stop.set()
        self.wake.set()
        self.thread.join(timeout=1)

    def _run(self) -> None:
        while not self.stop.is_set():
            try:
                if self.workflow.process_next():
                    continue
            except PublicationBusy:
                pass
            except Exception as error:
                self.logger.error("后台制作执行失败（%s）", type(error).__name__)
            try:
                if self.schedule.process_next():
                    continue
            except Exception as error:
                self.logger.error("定时制作执行失败（%s）", type(error).__name__)
            self.wake.wait(1)
            self.wake.clear()


def parse_day(value: str) -> date:
    try:
        day = date.fromisoformat(value)
        if value == day.isoformat():
            Window.for_date(day)
            return day
    except (ValueError, OverflowError):
        pass
    abort(400, "期次日期无效，请使用 YYYY-MM-DD。")


def search_query() -> str:
    return request.args.get("q", "").strip()[:10]


def create_app(workflow: DraftWorkflow, *, schedule_clock=None, auth=None, public_host=None, signing_key=None) -> Flask:
    app = Flask(__name__, template_folder=str(UI_ROOT), static_folder=str(UI_ROOT / "static"),
                static_url_path="/assets")
    app.config.from_mapping(
        TRUSTED_HOSTS=["127.0.0.1", "localhost"], MAX_CONTENT_LENGTH=8192, SECRET_KEY=token_urlsafe(32),
        SESSION_COOKIE_NAME="ai_signal_workbench", SESSION_COOKIE_SAMESITE="Strict",
    )
    if public_host:
        if auth is None or not signing_key:
            raise ValueError("公网工作台需要认证库和稳定签名密钥。")
        app.config.update(TRUSTED_HOSTS=[public_host], SECRET_KEY=signing_key,
                          SESSION_COOKIE_NAME="__Host-ai_signal_workbench",
                          SESSION_COOKIE_SECURE=True, SESSION_COOKIE_HTTPONLY=True,
                          SESSION_COOKIE_PATH="/")
    elif signing_key:
        app.config["SECRET_KEY"] = signing_key
    def brand_url(filename: str) -> str:
        return url_for("static", filename=f"brand/{filename}", v=brand_version(filename))

    app.jinja_env.globals.update(
        brand_url=brand_url,
        model_options=MODELS,
        sections=SECTIONS, section_titles={**SECTIONS, "github": "GitHub 开源项目"},
        stage_labels=STAGE_LABELS, status_labels=STATUS_LABELS, error_labels=ERROR_LABELS,
        collection_sources=SOURCE_LABELS,
        empty_labels=EMPTY_LABELS, publish_stage_labels=PUBLISH_STAGE_LABELS, display_time=display_time,
        elapsed=elapsed, csrf_token=csrf_token, finish_labels=FINISH_LABELS, validation_labels=VALIDATION_LABELS,
        validation_reasons=VALIDATION_REASONS,
        issue_filters=ISSUE_FILTERS, issue_buckets=ISSUE_BUCKETS, stage_progress=stage_progress, window_text=window_text,
    )
    workflow.initialize_storage()
    deletion_tokens = URLSafeSerializer(app.secret_key, salt="workbench-delete")
    schedule = ScheduledExecution(workflow.db_path, workflow.output, clock=schedule_clock)
    worker = WorkbenchWorker(workflow, app.logger, schedule)
    app.extensions["workbench_worker"] = worker
    app.extensions["scheduled_publication"] = schedule

    if auth is not None:
        from .workbench_auth import register_auth

        def validate_destination(target):
            from urllib.parse import parse_qs, urlsplit
            uri = urlsplit(target)
            if uri.path.endswith("/preview"):
                version = int(parse_qs(uri.query)["version"][0])
                try:
                    workflow.read_draft(parse_day(uri.path.split("/")[2]), version, allow_previous=True,
                                        generation=parse_qs(uri.query).get("generation", [""])[0])
                except ValueError:
                    return url_for("index")
            return target

        register_auth(app, auth, csrf_token, public=bool(public_host),
                      validate_destination=validate_destination)

    @app.before_request
    def protect_actions():
        if request.method == "POST":
            expected = session.get("csrf", "")
            submitted = request.form.get("csrf", "")
            if not expected or not compare_digest(expected.encode(), submitted.encode()):
                return render_template("message.html", message="表单已失效，请刷新后再提交。"), 403

    @app.after_request
    def protect_response(response):
        response.headers["Cache-Control"] = "no-store"
        response.headers["Content-Security-Policy"] = (
            "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; img-src 'self'; "
            "base-uri 'none'; frame-ancestors 'none'; form-action 'self'"
        )
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "same-origin" if auth is not None else "no-referrer"
        if request.endpoint in ("detail", "delete_issue", "issues"):
            response.headers["Referrer-Policy"] = "same-origin"
        return response

    @app.get("/favicon.ico")
    def favicon():
        return redirect(brand_url("favicon.ico"))

    @app.errorhandler(ActionConflict)
    def conflict(error):
        if request.endpoint == "delete_issue" and request.accept_mimetypes.best == "application/json":
            return jsonify(error=str(error)), 409
        g.navigation_counts = dict.fromkeys(ISSUE_FILTERS, "—")
        return render_template("message.html", message=str(error)), 409

    @app.context_processor
    def workspace_navigation():
        if "navigation_counts" in g:
            return {"counts": g.navigation_counts}
        counts = dict.fromkeys(ISSUE_FILTERS, 0)
        with workflow.read_database() as db:
            try:
                marker = workflow.publication_state(db).marker
            except ActionConflict:
                return {"counts": dict.fromkeys(ISSUE_FILTERS, "—")}
            for row in db.execute(
                WORKSPACE_DAYS + """
                SELECT COUNT(*) AS total,
                    (days.edition_date = :current OR editions.published_at_utc IS NOT NULL) AS published,
                    task.status, task.automatic_status, task.pending_action, task.restore_hold,
                    approval.status AS approval_status, approval.restore_hold AS approval_held
                """ + WORKSPACE_JOINS + """
                GROUP BY published, task.status, task.automatic_status, task.pending_action, task.restore_hold,
                    approval.status, approval.restore_hold
                """,
                {"current": marker.edition_date if marker else None},
            ):
                counts["all"] += row["total"]
                bucket = ISSUE_BUCKETS.get(issue_status(row, row["published"], row["approval_status"], row["approval_held"]))
                if bucket:
                    counts[bucket] += row["total"]
        g.navigation_counts = counts
        return {"counts": counts}

    def list_issues(limit: int = -1, *, database=None):
        with (workflow.read_database() if database is None else nullcontext(database)) as db:
            publication = workflow.publication_state(db)
            rows = db.execute(
                WORKSPACE_DAYS + """
                SELECT days.edition_date, editions.published_at_utc, task.status, task.current_stage,
                    task.initiated_by, task.updated_at_utc, task.draft_version, task.automatic_status,
                    task.automatic_stage, task.pending_action, task.restore_hold,
                    approval.status AS approval_status, approval.restore_hold AS approval_held
                """ + WORKSPACE_JOINS + " ORDER BY days.edition_date DESC LIMIT :limit",
                {"current": publication.marker.edition_date if publication.marker else None, "limit": limit},
            )
            return [
                issue_row(row["edition_date"], dict(row),
                          publication.published_at(row["edition_date"], row["published_at_utc"]),
                          row["approval_status"], row["approval_held"])
                for row in rows
            ]

    @app.context_processor
    def search_context():
        return {"search": search_query()}

    @app.get("/")
    def index():
        issues = list_issues(limit=4)
        try:
            focus = read_issue(date.fromisoformat(issues[0]["date"]))[0] if issues else None
        except NotFound:
            # The first row was deleted after the list read. Refill and select from one fresh snapshot.
            with workflow.read_database() as db:
                issues = list_issues(limit=4, database=db)
                focus = read_issue(date.fromisoformat(issues[0]["date"]), database=db)[0] if issues else None
        return render_template("index.html", workspace_issues=issues, focus=focus, today=datetime.now(BEIJING).date(),
                               page="overview", page_title="工作概览")

    @app.get("/issues")
    def issues():
        selected = request.args.get("status", "all")
        if selected not in ISSUE_FILTERS:
            selected = "all"
        search = search_query()
        with workflow.read_database() as db:
            public_pending = pending_public_deletion(db)
            rows = [] if public_pending else list_issues(database=db)
            pending_deletions = sorted(pending_deletion_cleanups(db, workflow.output),
                                       key=lambda row: row["edition_date"], reverse=True)
        has_results = any(
            search in issue["date"] and (selected == "all" or ISSUE_BUCKETS.get(issue["status"]) == selected)
            for issue in rows
        )
        return render_template("issues.html", page="list", page_title=ISSUE_FILTERS[selected][1],
                               pending_deletions=pending_deletions, public_pending=public_pending,
                               selected=selected, workspace_issues=rows, has_results=has_results)

    def model_display(resolve):
        try:
            model, source = resolve()
        except InvalidModelConfiguration as error:
            return {"model": None, "label": "默认配置无效", "source": "invalid", "error": str(error)}
        return {"model": model, "label": MODELS.get(model, model), "source": source, "error": None}

    @app.get("/issues/calendar")
    def calendar_dates():
        with workflow.read_database() as db:
            publication = workflow.publication_state(db)
            rows = db.execute(
                WORKSPACE_DAYS + "SELECT edition_date FROM days ORDER BY edition_date DESC",
                {"current": publication.marker.edition_date if publication.marker else None},
            ).fetchall()
            model = model_display(lambda: default_model(db))
            deletions = db.execute("""SELECT edition_date, id, status FROM issue_deletions
                                      WHERE sequence IN (SELECT MAX(sequence) FROM issue_deletions GROUP BY edition_date)""").fetchall()
        now = datetime.now(UTC)
        return jsonify(today=now.astimezone(BEIJING).date().isoformat(), closed=latest_closed(now).isoformat(),
                       latest=publication.latest_date, model=model,
                       dates=[[row[0], url_for("detail", edition=row[0])] for row in rows],
                       generations={row["edition_date"]: row["id"] for row in deletions},
                       cleaning=[row["edition_date"] for row in deletions if row["status"] == "pending"])

    def read_issue(day: date, *, include_content: bool = False, database=None):
        edition = day.isoformat()
        with (workflow.read_database() if database is None else nullcontext(database)) as db:
            publication = workflow.publication_state(db)
            records = TaskRecords(db, edition)
            deletion = latest_issue_deletion(db, edition)
            task = records.snapshot(str(workflow.artifact_root))
            row = db.execute("SELECT published_at_utc FROM editions WHERE edition_date = ?",
                             (edition,)).fetchone()
            published = publication.published_at(edition, row["published_at_utc"] if row else None)
            if deletion and task is None and not published:
                abort(404)
            approval = ApprovalRecords(db, edition).latest()
            usage = None if include_content else edition_usage(db, edition, task, published=bool(published))
            states = read_section_status(db, edition) if published else {}
            official_counts = None
            if published:
                official_counts = {section: state["item_count"] for section, state in states.items()}
                missing = SECTIONS.keys() - official_counts.keys()
                if missing and row is not None:
                    stored_counts = dict(db.execute(
                        "SELECT section, COUNT(*) FROM items WHERE edition_date = ? GROUP BY section", (edition,),
                    ).fetchall())
                    official_counts.update({section: stored_counts.get(section, 0) for section in missing})
            issue = issue_view(day, task, published, approval, usage=usage, official_counts=official_counts)
            issue["generation"] = deletion["id"] if deletion else ""
            issue["return_status"] = issue_return_status()
            fingerprint, reason, _, _, plan = deletion_state(
                db, edition, publication.marker, output=workflow.output, private=workflow.db_path.parent,
            )
            issue["delete_reason"] = reason
            issue["delete_kind"] = plan.kind if plan else None
            issue["delete_fallback"] = plan.replacement.edition_date if plan and plan.replacement else None
            issue["delete_token"] = (deletion_tokens.dumps([edition, issue["generation"], fingerprint])
                                     if fingerprint and request.endpoint != "status" else None)
            issue["revision"] += ":" + (fingerprint or reason or "") + ":" + issue["generation"]
            if published and publication.marker and publication.marker.edition_date == edition and row and row[0]:
                current_backup = workflow.publication_snapshot(db, publication.marker, current=True)
                backup = issue["automatic_backup"] or (issue["publication"] or {}).get("backup_status")
                issue["current_snapshot_missing"] = not current_backup and backup not in ("queued", "running")
                issue["revision"] += ":" + str(issue["current_snapshot_missing"])
            content = None
            if published and include_content:
                _, items = read_edition(db, edition)
                content = content_view(items, states)
            can_make = publication.allows_production(edition) and day <= latest_closed(datetime.now(UTC))
            if can_make and not include_content:
                issue["default_model"] = model_display(lambda: default_model(db))
                active = (task or {}).get("active_artifacts", {}).get("analyze")
                issue["reusable_analysis"] = bool(active)
                issue["previous_model"] = ((active or {}).get("summary") or {}).get("model")
            return issue, content, can_make

    @app.get("/issues/<edition>")
    def detail(edition):
        issue, _, can_make = read_issue(parse_day(edition))
        return render_template("detail.html", issue=issue, can_make=can_make,
                               page="detail", page_title="期次详情")

    @app.get("/issues/<edition>/status")
    def status(edition):
        issue, _, _ = read_issue(parse_day(edition))
        if issue["status"] == "missing":
            abort(404)
        return jsonify(issue)

    @app.get("/issues/<edition>/preview")
    def preview(edition):
        day = parse_day(edition)
        version = request.args.get("version", type=int)
        generation = request.args.get("generation", "")
        with workflow.read_database() as db:
            deletion = latest_issue_deletion(db, edition)
            if deletion and not TaskRecords(db, edition).task():
                abort(404)
        try:
            draft = workflow.read_draft(day, version, allow_previous=True, generation=generation)
        except ValueError as error:
            return render_template("message.html", message=str(error), edition=edition), 409
        issue, _, can_make = read_issue(day)
        if issue["generation"] != generation:
            raise ActionConflict("期次已变更，请刷新后重新预览。")
        receipt = issue["publication"]
        can_publish = can_make and issue["version"] == version and (
            issue["status"] in ("ready_for_review", "restored_publish")
            or (issue["status"] == "publish_failed" and receipt["error"] == "approval_invalid")
        )
        can_regenerate = can_make and issue["version"] == version and issue["status"] in (
            "ready_for_review", "publish_failed", "restored_publish",
        )
        return render_template("preview.html", issue=issue, can_publish=can_publish, can_regenerate=can_regenerate,
                               previous_draft=(issue["previous_draft"] or issue["version"] != version
                                               or (receipt and receipt["error"] == "github_recent_conflict")),
                               preview_version=version,
                               content=content_view(draft.items, draft.section_status),
                               page="preview", page_title="草稿预览")

    @app.get("/issues/<edition>/published")
    def published_brief(edition):
        issue, content, _ = read_issue(parse_day(edition), include_content=True)
        if content is None:
            abort(404)
        return render_template("preview.html", issue=issue, content=content,
                               page="published-brief", page_title="已发布简报")

    def submit(day: date, action: str, **options):
        edition = day.isoformat()
        try:
            if action == "publish":
                workflow.submit_publication(day, generation=request.form.get("generation", ""), **options)
            else:
                workflow.submit_action(day, action, generation=request.form.get("generation", ""), **options)
        except ActionConflict as error:
            return render_template("message.html", message=str(error), edition=edition), 409
        except (ValueError, OverflowError) as error:
            return render_template("message.html", message=str(error), edition=edition), 400
        worker.wake.set()
        return redirect(url_for("detail", edition=edition, status=issue_return_status(), q=search_query() or None), code=303)

    credential_state = register_config_settings(app, workflow)

    @app.route("/settings/deepseek", methods=["GET", "POST"])
    def deepseek_settings():
        error = None
        if request.method == "POST":
            value = request.form.get("model")
            try:
                if value is None:
                    raise ValueError("请选择要保存的模型。")
                workflow.set_default_model(value)
            except ValueError as invalid:
                error = str(invalid)
            else:
                flash("默认模型设置已保存。" if value else "已恢复部署默认模型。")
                return redirect(url_for("deepseek_settings"), code=303)
        with workflow.read_database() as db:
            current = model_display(lambda: default_model(db))
        return render_template("deepseek_settings.html", page="settings", page_title="模型设置",
                               model=current["model"], source=current["source"],
                               error=error, credential=credential_state("deepseek")), 400 if error else 200

    @app.route("/settings/schedule", methods=["GET", "POST"])
    def schedule_settings():
        error = None
        enabled_input = local_time = None
        hour = minute = None
        if request.method == "POST":
            enabled_input = request.form.get("enabled", "0")
            local_time = request.form.get("local_time", "")
            try:
                if enabled_input not in ("0", "1"):
                    raise ValueError("请核对计划启用选项。")
                if "hour" in request.form or "minute" in request.form:
                    hour = request.form.get("hour", "")
                    minute = request.form.get("minute", "")
                    if not all(1 <= len(part) <= 2 and part.isascii() and part.isdecimal()
                               for part in (hour, minute)):
                        raise ValueError("请输入有效的小时和分钟。")
                    local_time = f"{hour.zfill(2)}:{minute.zfill(2)}"
                schedule.save_schedule(enabled_input == "1", local_time)
            except ValueError as invalid:
                error = str(invalid)
            else:
                worker.wake.set()
                flash("每日计划已保存。")
                return redirect(url_for("schedule_settings"), code=303)
        plan = schedule.get_schedule()
        if hour is None:
            hour, _, minute = (plan.local_time if local_time is None else local_time).partition(":")
        next_run = plan.next_run(schedule.clock())
        return render_template(
            "schedule_settings.html", page="schedule", page_title="定时发布", plan=plan,
            next_run=utc_text(next_run) if next_run else None,
            next_edition=latest_closed(next_run) if next_run else None, runs=schedule.run_history(),
            enabled=plan.enabled if enabled_input is None else enabled_input == "1",
            hour=hour, minute=minute,
            error=error, schedule_reason=schedule_reason, schedule_status=schedule_status,
        ), 400 if error else 200

    @app.get("/settings/schedule/preview")
    def schedule_preview():
        try:
            next_run = schedule.preview_schedule(True, request.args.get("time", ""))
        except ValueError:
            abort(400)
        return jsonify(date=next_run.date().isoformat(), edition=latest_closed(next_run).isoformat())

    @app.post("/settings/schedule/action")
    def schedule_action():
        key = request.form.get("scheduled_at_utc", "")
        version = request.form.get("version", type=int)
        action = request.form.get("action")
        action_id = request.form.get("action_id")

        def feedback(message, status):
            return render_template("message.html", message=message,
                                   return_url=url_for("schedule_settings"), return_label="返回定时发布"), status

        try:
            if utc_text(datetime.fromisoformat(key)) != key or not key.endswith("Z"):
                raise ValueError()
        except (ValueError, OverflowError):
            return feedback("定时触发时间无效。", 400)
        if (version is None or not 0 <= version < 2**63 or action not in ("restore", "retry")
                or (action == "restore" and not action_id) or (action == "retry" and action_id is not None)):
            return feedback("请核对定时操作及尝试版本。", 400)
        try:
            accepted = schedule.submit_retry(key, version, action=action, action_id=action_id)
        except ValueError as error:
            return feedback(str(error), 409)
        worker.wake.set()
        flash(f"已确认恢复（尝试 v{accepted}）。" if action == "restore" else f"重试已接受（尝试 v{accepted}）。")
        return redirect(url_for("schedule_settings", _anchor="schedule-history"), code=303)

    @app.post("/issues")
    def start():
        return submit(parse_day(request.form.get("date", "")), "start", model=request.form.get("model"),
                      displayed_default=request.form.get("displayed_default"))

    @app.post("/issues/<edition>/retry")
    def retry(edition):
        if "version" in request.form:
            return submit(parse_day(edition), "publish", version=request.form.get("version", type=int), retry=True)
        return submit(parse_day(edition), "retry", attempt_count=request.form.get("attempts", type=int),
                      model=request.form.get("model"), switch_model=request.form.get("switch_model") == "1",
                      displayed_default=request.form.get("displayed_default"))

    @app.post("/issues/<edition>/regenerate")
    def regenerate(edition):
        return submit(parse_day(edition), "regenerate", version=request.form.get("version", type=int),
                      model=request.form.get("model"), displayed_default=request.form.get("displayed_default"))

    @app.post("/issues/<edition>/resume")
    def resume_restored(edition):
        return submit(parse_day(edition), "resume_restored")

    @app.post("/issues/<edition>/publish")
    def confirm_publication(edition):
        return submit(parse_day(edition), "publish", version=request.form.get("version", type=int))

    def issue_return_status():
        status = request.args.get("status")
        return status if status in ISSUE_FILTERS and status != "all" else None

    def deletion_origin():
        from .workbench_auth import same_origin
        origin = request.headers.get("Origin")
        referer = request.headers.get("Referer")
        if origin is not None and not same_origin(origin):
            abort(403)
        if origin is None and referer and not same_origin(referer, referer=True):
            abort(403)

    def deletion_result(day, result):
        message = f"已删除 {day} 期。" if result.complete else f"{day} 期已从工作台移除，私有产物清理待完成。"
        if result.public_updated:
            message += "公开简报已更新。"
        if result.retained_legacy:
            message += "旧版自动制作文件无法确认由本库独占，已保留。"
        flash(message)
        return redirect(url_for("issues", status=issue_return_status(), q=search_query() or None), code=303)

    @app.route("/issues/<edition>/delete", methods=["GET", "POST"])
    def delete_issue(edition):
        day = parse_day(edition)
        if request.method != "POST":
            issue, _, _ = read_issue(day)
            if not issue["delete_token"]:
                if not issue["delete_reason"]:
                    abort(404)
                raise ActionConflict(issue["delete_reason"])
            return render_template("issue_delete.html", issue=issue, page_title="确认删除期次")
        deletion_origin()
        try:
            target, generation, fingerprint = deletion_tokens.loads(request.form.get("confirmation", ""))
        except (BadSignature, TypeError, ValueError):
            abort(400)
        if target != edition:
            abort(400)
        try:
            result = workflow.delete_issue(day, generation, fingerprint)
        except LookupError:
            abort(404)
        except (PublicationBusy, DeletionConflict) as error:
            raise ActionConflict(str(error)) from error
        return deletion_result(day, result)

    @app.post("/issues/<edition>/delete/cleanup")
    def retry_issue_cleanup(edition):
        day = parse_day(edition)
        deletion_origin()
        try:
            result = workflow.retry_deletion_cleanup(day, request.form.get("operation"))
        except LookupError:
            abort(404)
        except PublicationBusy as error:
            raise ActionConflict(str(error)) from error
        return deletion_result(day, result)

    return app


def csrf_token() -> str:
    if "csrf" not in session:
        session["csrf"] = token_urlsafe(32)
    return session["csrf"]


def serve(db: Path, output: Path, port: int) -> None:
    app = create_app(DraftWorkflow(db, output))
    with app.extensions["workbench_worker"]:
        app.run(host="127.0.0.1", port=port, debug=False, use_reloader=False, load_dotenv=False)
