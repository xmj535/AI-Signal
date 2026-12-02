"""Flask login routes and the workbench's default-deny access boundary."""
from secrets import compare_digest
import sqlite3
from urllib.parse import parse_qs, urlsplit

from flask import abort, g, jsonify, redirect, render_template, request, session, url_for
from werkzeug.exceptions import HTTPException

from .auth import AuthError
from .credentials import CredentialStorageError
from .workbench_views import ISSUE_FILTERS


LOGIN_ENDPOINTS = {"login", "verify_login", "back_to_login", "favicon"}
LOGIN_ASSETS = {"auth.css", "auth.js", "brand/aisignal-workbench.png", "brand/favicon.ico"}
RETURN_ENDPOINTS = {"index", "issues", "detail", "preview", "published_brief",
                    "collection_settings", "deepseek_settings", "schedule_settings", "delete_issue"}
BACKGROUND_ENDPOINTS = {"status", "calendar_dates", "schedule_preview", "auth_session", "static", "favicon"}
ASYNC_ENDPOINTS = {"status", "calendar_dates", "schedule_preview", "auth_session"}


def normalized_target(app, target):
    if (not target.startswith("/") or target.startswith("//") or len(target) > 512
            or any(ord(char) < 32 or ord(char) == 127 for char in target)):
        return "/"
    uri = urlsplit(target)
    if uri.scheme or uri.netloc or uri.fragment or any(char in uri.path for char in ("%", "\\")):
        return "/"
    try:
        endpoint, params = app.url_map.bind(request.host).match(uri.path, method="GET")
    except HTTPException:
        return "/"
    if endpoint not in RETURN_ENDPOINTS:
        return "/"
    if "edition" in params:
        from .workbench import parse_day
        try:
            params["edition"] = parse_day(params["edition"]).isoformat()
        except HTTPException:
            return "/"
    query = parse_qs(uri.query, keep_blank_values=True)
    search = query.get("q", [""])[0]
    if endpoint in {"issues", "detail", "preview", "published_brief", "delete_issue"} and search:
        params["q"] = search.strip()[:10]
    if endpoint in {"issues", "detail", "preview", "delete_issue"}:
        status = query.get("status", [""])[0]
        if status in ISSUE_FILTERS:
            params["status"] = status
    if endpoint == "preview":
        version = query.get("version", [""])[0]
        if len(version) > 12 or not version.isascii() or not version.isdecimal() or not int(version):
            return "/"
        params["version"] = int(version)
        generation = query.get("generation", [""])[0]
        if generation:
            if len(generation) != 32 or any(char not in "0123456789abcdef" for char in generation):
                return "/"
            params["generation"] = generation
    return url_for(endpoint, **params)


def same_origin(origin, *, referer=False):
    try:
        uri = urlsplit(origin)
        return (uri.scheme == request.scheme and uri.netloc.lower() == request.host.lower()
                and (referer or not (uri.path or uri.query or uri.fragment)))
    except ValueError:
        return False


def current_target(app):
    if request.method != "POST":
        return normalized_target(app, request.full_path)
    referer = request.headers.get("Referer", "")
    if same_origin(referer, referer=True):
        uri = urlsplit(referer)
        return normalized_target(app, uri.path + ("?" + uri.query if uri.query else ""))
    return "/"


def register_auth(app, auth, csrf_token, *, public=False, validate_destination):
    app.jinja_env.globals["workbench_auth"] = True

    def enhanced():
        return request.headers.get("X-AISignal-Request") == "login"

    def replace_cookie(key, handle):
        session.clear()
        session[key] = handle
        csrf_token()

    def login_url(target="/", *, expired=False, back=False, challenge_expired=False):
        return url_for("login", next=target if target != "/" else None,
                       expired=1 if expired else None, back=1 if back else None,
                       challenge_expired=1 if challenge_expired else None)

    def step_response(location, *, completed=False):
        if enhanced():
            return jsonify(location=location, completed=completed)
        return redirect(location, 303)

    def render_login(*, verify=False, error=None, username="", focus=None, status=200, retry=0,
                     invalid_account=False):
        g.navigation_counts = {}
        target = "verify_login" if verify else "login"
        if enhanced():
            response = jsonify(error=error, focus=focus, invalid_account=invalid_account)
        else:
            response = app.make_response(render_template(
                "login.html", verify=verify, error=error, username=username, focus=focus,
                invalid_account=invalid_account,
                form_url=request.full_path if request.endpoint == "login" else url_for(target),
                expired=bool(not verify and request.args.get("expired") == "1"),
            ))
        response.status_code = status
        if retry:
            response.headers["Retry-After"] = str(retry)
        return response

    @app.before_request
    def require_auth():
        if public and (not request.is_secure or request.host.lower() not in {
                app.config["TRUSTED_HOSTS"][0], app.config["TRUSTED_HOSTS"][0] + ":443"}):
            abort(400)
        endpoint = request.endpoint
        if endpoint in LOGIN_ENDPOINTS or (
                endpoint == "static" and request.view_args["filename"] in LOGIN_ASSETS):
            return None
        handle = session.get("auth_session")
        if auth.authenticated(handle):
            g.workbench_authenticated = True
            return None
        target = current_target(app)
        location = login_url(target, expired=bool(handle))
        # Keep a signed, expired handle until login is loaded, so parallel requests
        # and a later pageshow probe can still distinguish expiry from first access.
        if request.headers.get("X-AISignal-Request") or endpoint in ASYNC_ENDPOINTS:
            return jsonify(error="auth_required", login_url=location), 401
        return redirect(location, 303 if request.method == "POST" else 302)

    @app.before_request
    def protect_auth_forms():
        if request.method != "POST":
            return None
        origin = request.headers.get("Origin")
        if public and not (same_origin(origin) if origin is not None else
                           same_origin(request.headers.get("Referer", ""), referer=True)):
            abort(403)
        if request.endpoint not in LOGIN_ENDPOINTS:
            return None
        verified = session.get("csrf", "")
        received = request.form.get("csrf", "")
        if not verified or not compare_digest(verified.encode(), received.encode()):
            has_challenge = request.endpoint != "login" and auth.flow(session.get("auth_flow"), "totp") is not None
            return render_login(verify=has_challenge, status=403,
                                error="表单已失效，请刷新后再提交。")
        return None

    @app.before_request
    def mark_navigation():
        if (getattr(g, "workbench_authenticated", False) and request.endpoint not in BACKGROUND_ENDPOINTS
                and request.method in {"GET", "POST"} and
                request.headers.get("X-AISignal-Request", "navigate") in {"navigate", "action"}):
            g.auth_activity = True

    @app.after_request
    def record_activity(response):
        if getattr(g, "auth_activity", False) and response.status_code < 400:
            handle = session.get("auth_session")
            if handle:
                try:
                    auth.authenticated(handle, activity=True)
                except (CredentialStorageError, sqlite3.Error):
                    app.logger.warning("auth.activity_unavailable", exc_info=False)
        return response

    @app.route("/login", methods=["GET", "POST"])
    def login():
        if auth.authenticated(session.get("auth_session")):
            return step_response(validate_destination(normalized_target(app, request.args.get("next", ""))))
        if request.method != "POST":
            if auth.flow(session.get("auth_flow"), "totp") is not None:
                return redirect(url_for("verify_login"))
            handle = session.get("auth_flow")
            active = auth.flow(handle, "password")
            destination = normalized_target(app, request.args.get("next", ""))
            if active is None or (request.args.get("next") and destination != active["return_path"]):
                try:
                    replace_cookie("auth_flow", auth.begin(destination, discard=handle))
                except AuthError as error:
                    return render_login(error=str(error), status=error.status, retry=error.retry)
            focus = {"back": "as-password", "expired": "as-user"}
            return render_login(focus=next((field for key, field in focus.items() if request.args.get(key) == "1"), None),
                                error=str(auth.expired()) if request.args.get("challenge_expired") == "1" else None)
        username = request.form.get("username", "")
        password = request.form.get("password", "")
        if not username.strip() or not password:
            return render_login(error="请输入账号和密码。", username=username[:64], status=422,
                                focus="as-user" if not username.strip() else "as-password")
        try:
            handle = auth.verify_password(session.get("auth_flow"), username, password, request.remote_addr or "")
        except AuthError as error:
            if error.status == 410:
                session.clear()
                return step_response(login_url(normalized_target(app, request.args.get("next", "")), expired=True))
            return render_login(error=str(error), username=username[:64], focus="as-password",
                                status=error.status, retry=error.retry, invalid_account=error.status == 422)
        replace_cookie("auth_flow", handle)
        return step_response(url_for("verify_login"))

    @app.route("/login/verify", methods=["GET", "POST"])
    def verify_login():
        handle = session.get("auth_flow")
        flow = auth.flow(handle, "totp")
        if flow is None:
            return step_response(login_url(auth.flow_target(handle), challenge_expired=bool(handle)))
        if request.method != "POST":
            return render_login(verify=True, focus="as-code")
        try:
            handle, target = auth.verify_totp(handle, request.form.get("code", ""), request.remote_addr or "")
        except AuthError as error:
            if error.status == 410:
                session.clear()
                return step_response(login_url(flow["return_path"], challenge_expired=True))
            return render_login(verify=True, error=str(error), focus="as-code", status=error.status, retry=error.retry)
        destination = validate_destination(flow["return_path"])
        replace_cookie("auth_session", handle)
        return step_response(destination, completed=True)

    @app.post("/login/back")
    def back_to_login():
        handle = session.get("auth_flow")
        target = auth.back(handle)
        if target is None:
            return step_response(login_url(auth.flow_target(handle), challenge_expired=bool(handle)))
        try:
            replace_cookie("auth_flow", auth.begin(target))
        except AuthError as error:
            return render_login(error=str(error), status=error.status, retry=error.retry)
        return step_response(login_url(target, back=True))

    @app.post("/logout")
    def logout():
        auth.logout(session["auth_session"])
        session.clear()
        return redirect(url_for("login", logout=1), 303)

    @app.get("/auth/session")
    def auth_session():
        return "", 204

    @app.errorhandler(CredentialStorageError)
    @app.errorhandler(sqlite3.Error)
    def auth_storage_unavailable(error):
        app.logger.error("workbench.storage_unavailable", exc_info=False)
        return "暂时无法读取工作台存储，请稍后再试。", 503
