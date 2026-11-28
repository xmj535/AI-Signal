"""Collection and credential actions for the workbench."""
import json
import sqlite3
from collections import OrderedDict
from hashlib import sha256
from hmac import compare_digest, digest
from threading import Lock
from time import monotonic
from uuid import uuid4

from flask import abort, jsonify, redirect, render_template, request, session, url_for
from itsdangerous import BadData, URLSafeTimedSerializer

from . import collection_settings as sources
from .collection_settings import SettingsError
from .credentials import CredentialStorageError, validate_secret
from .runtime_settings import RuntimeSettings
from .settings_probes import probe_credential, probe_feed
from .workbench_views import CONFIG_CATEGORIES, CONFIG_FEED_LABELS, CONFIG_PROBE_LABELS


CHECK_LIFETIME = 300


class FeedChecks:
    def __init__(self):
        self.entries = OrderedDict()
        self.lock = Lock()

    def begin(self, key):
        marker = uuid4().hex
        with self.lock:
            self.entries[key] = (monotonic() + CHECK_LIFETIME, marker, "checking")
            self.entries.move_to_end(key)
            while len(self.entries) > 256:
                self.entries.popitem(last=False)
        return marker

    def finish(self, key, marker, outcome):
        with self.lock:
            record = self.entries.get(key)
            if not record or record[1] != marker:
                raise sources.conflict()
            self.entries[key] = (record[0], marker, outcome)

    def for_save(self, key):
        with self.lock:
            record = self.entries.get(key)
            if record is None or record[0] < monotonic():
                return None
            if record[2] not in ("ok", "empty"):
                raise SettingsError("请修正订阅地址并重新测试。", code=record[2])
            return record[2]


class CredentialChecks:
    """Order tests by when they start, independently of when providers respond."""

    def __init__(self):
        self.entries = OrderedDict()
        self.lock = Lock()

    def begin(self, candidate):
        marker = uuid4().hex
        with self.lock:
            self.entries[candidate] = (marker, False)
            self.entries.move_to_end(candidate)
            if len(self.entries) > 256:
                self.entries.popitem(last=False)
        return marker

    def finish(self, candidate, marker, success):
        with self.lock:
            if self.entries.get(candidate) != (marker, False):
                raise sources.conflict()
            self.entries[candidate] = (marker, success)

    def commit(self, candidate, marker, save):
        with self.lock:
            if self.entries.get(candidate) != (marker, True):
                raise proof_required()
            record = save()
            del self.entries[candidate]
            return record


def proof_required():
    return SettingsError("请重新测试当前凭据后再保存。", code="proof")


def register_config_settings(app, workflow):
    app.jinja_env.globals.update(config_categories=CONFIG_CATEGORIES, feed_checks=CONFIG_FEED_LABELS,
                                 credential_checks=CONFIG_PROBE_LABELS)
    runtime = RuntimeSettings(workflow.db_path)
    checks = FeedChecks()
    credential_checks = CredentialChecks()
    proofs = URLSafeTimedSerializer(app.secret_key, salt="ai-signal-credential-proof")
    hmac_key = app.secret_key.encode()

    def credential_state(service):
        try:
            return runtime.credential(service).read().public()
        except (CredentialStorageError, sqlite3.Error):
            return {"configured": False, "version": None, "status": "credential_storage", "checked_at": None}

    def version(name):
        value = request.form.get(name, "")
        if not value.isascii() or not value.isdecimal() or len(value) > 18:
            raise SettingsError("配置版本无效，请刷新后重试。", status=400)
        return int(value)

    def response(endpoint, *, message="", error=None, **payload):
        if request.accept_mimetypes.best == "application/json":
            if error:
                return jsonify(ok=False, code=error.code, message=str(error), **payload), error.status
            return jsonify(ok=True, message=message, **payload)
        if error:
            label = "返回采集设置" if endpoint == "collection_settings" else "返回模型设置"
            return render_template("message.html", message=str(error), return_url=url_for(endpoint),
                                   return_label=label), error.status
        return redirect(url_for(endpoint), code=303)

    def read_source_rows():
        with workflow.read_database() as db:
            return sources.rows(db)

    def source_fragment():
        return render_template("config_sources.html", sources=read_source_rows())

    def validate_candidate(source_id, revision):
        values = sources.fields(request.form.get("category", ""), request.form.get("name", ""),
                                request.form.get("url", ""))
        with workflow.read_database() as db:
            if source_id is not None:
                sources.source_at(db, source_id, revision)
            sources.require_unique(db, values, source_id or 0)
            key = (session["csrf"], sources.identity(db), source_id, revision, values[3])
        return values, key

    @app.get("/settings/collection")
    def collection_settings():
        source_rows = read_source_rows()
        credential = credential_state("github")
        return render_template("collection_settings.html", page="collection", page_title="采集设置",
                               sources=source_rows, credential=credential)

    @app.post("/settings/collection/sources")
    @app.post("/settings/collection/sources/<int:source_id>/edit")
    def save_news_source(source_id=None):
        try:
            revision = version("revision") if source_id is not None else None
            values, key = validate_candidate(source_id, revision)
            check = checks.for_save(key)
            with workflow._write_database() as db:
                source_id = sources.save_source(db, values, source_id, revision, check)
            return response("collection_settings", html=source_fragment(), source_id=source_id, message="新闻源已保存。")
        except SettingsError as error:
            return response("collection_settings", error=error)
        except sqlite3.Error:
            return response("collection_settings", error=SettingsError("新闻源存储暂不可用。", status=503))

    @app.post("/settings/collection/sources/test")
    def test_news_source():
        try:
            source_id = version("source_id") if request.form.get("source_id") else None
            revision = version("revision") if source_id is not None else None
            values, key = validate_candidate(source_id, revision)
            marker = checks.begin(key)
            outcome = probe_feed(values[2])
            checks.finish(key, marker, outcome)
            return response("collection_settings", outcome=outcome, message=CONFIG_FEED_LABELS[outcome][0])
        except SettingsError as error:
            return response("collection_settings", error=error)
        except sqlite3.Error:
            return response("collection_settings", error=SettingsError("新闻源存储暂不可用。", status=503))

    @app.post("/settings/collection/sources/<int:source_id>/<any(test,toggle,remove):action>")
    def update_news_source(source_id, action):
        try:
            revision = version("revision")
            if action == "test":
                with workflow._write_database() as db:
                    url, marker = sources.begin_check(db, source_id, revision)
                outcome = probe_feed(url)
                with workflow._write_database() as db:
                    sources.finish_check(db, source_id, revision, marker, outcome)
                message = CONFIG_FEED_LABELS[outcome][0]
            else:
                enabled = None
                if action == "toggle":
                    value = request.form.get("enabled")
                    if value not in ("0", "1"):
                        raise SettingsError("请选择启用或停用。", status=400)
                    enabled = value == "1"
                with workflow._write_database() as db:
                    sources.change_source(db, source_id, revision, enabled=enabled)
                message = {"remove": "新闻源已移除。", "toggle": "新闻源状态已保存。"}[action]
            return response("collection_settings", html=source_fragment(), source_id=source_id, message=message)
        except SettingsError as error:
            return response("collection_settings", error=error)
        except sqlite3.Error:
            return response("collection_settings", error=SettingsError("新闻源存储暂不可用。", status=503))

    def binding(*parts):
        data = json.dumps(parts).encode()
        return digest(hmac_key, data, sha256).hex()

    @app.post("/settings/collection/github/<any(test,save,clear):action>", defaults={"service": "github"})
    @app.post("/settings/deepseek/credential/<any(test,save,clear):action>", defaults={"service": "deepseek"})
    def credential_action(service, action):
        endpoint = "collection_settings" if service == "github" else "deepseek_settings"
        try:
            revision = version("version")
            store = runtime.credential(service)
            candidate_mode = action == "save" or request.form.get("mode") == "candidate"
            if action in ("test", "save") and candidate_mode:
                secret = validate_secret(request.form.get("secret", ""))
                candidate = binding(store.context.decode("ascii"), revision, secret)
                expected = binding(session["csrf"], candidate)
                if store.read().version != revision:
                    raise sources.conflict()
                if action == "test":
                    marker = credential_checks.begin(candidate)
                    outcome = probe_credential(service, secret)
                    if store.read().version != revision:
                        raise sources.conflict()
                    credential_checks.finish(candidate, marker, outcome == "ok")
                    result = {"outcome": outcome, "message": CONFIG_PROBE_LABELS[outcome][0]}
                    if outcome == "ok":
                        result["proof"] = proofs.dumps([expected, marker])
                    return response(endpoint, **result)
                try:
                    verified = proofs.loads(request.form.get("proof", ""), max_age=CHECK_LIFETIME)
                except BadData:
                    verified = None
                if (not isinstance(verified, list) or len(verified) != 2
                        or not all(isinstance(part, str) for part in verified)
                        or not compare_digest(verified[0], expected)):
                    raise proof_required()
                record = credential_checks.commit(candidate, verified[1], lambda: store.save(revision, secret))
                message = "凭据已保存。"
            elif action == "test" and request.form.get("mode") == "current":
                checking = store.begin_check(revision, allow_anonymous=service == "github")
                outcome = probe_credential(service, checking.value)
                record = store.finish_check(revision, checking.active_check, outcome)
                message = CONFIG_PROBE_LABELS[outcome][0]
            elif action == "clear":
                record = store.clear(revision)
                message = "凭据已清除。"
            else:
                abort(400)
            state = record.public()
            html = render_template("config_credential.html", service=service, credential=state)
            return response(endpoint, state=state, html=html, message=message)
        except SettingsError as error:
            return response(endpoint, error=error)
        except sqlite3.Error:
            return response(endpoint, error=CredentialStorageError())

    return credential_state
