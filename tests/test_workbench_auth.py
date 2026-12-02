from concurrent.futures import ThreadPoolExecutor
from itertools import product
from pathlib import Path
from secrets import token_urlsafe
from tempfile import TemporaryDirectory
from threading import Barrier, Event
from unittest import TestCase
from unittest.mock import patch
import re

from cryptography.fernet import Fernet
import pyotp

from ai_signal.auth import Auth, AuthError, SESSION_IDLE, SESSION_MAX, digest
from ai_signal.credentials import _private_directory
from ai_signal.draft_workflow import DraftWorkflow
from ai_signal.workbench import create_app
from ai_signal.workbench_deploy import public_app


class WorkbenchAuthTest(TestCase):
    password = "  独立 Test Password 42  "
    new_password = "replacement Password 62"
    username = "test-admin"
    host = "https://manage.example.test"

    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.path = self.root / "auth" / "auth.sqlite3"
        self.db = self.root / "brief" / "brief.sqlite3"
        self.output = self.root / "public" / "index.html"
        self.seed = pyotp.random_base32()
        self.key = Fernet.generate_key()
        self.clock = 1_800_000_000
        self.signing = token_urlsafe(32)
        self.auth = Auth(self.path, self.key, clock=lambda: self.clock, ready=False)
        self.auth.setup(self.username, self.password, self.seed, self.code())
        self.clock += 30
        self.auth = Auth(self.path, self.key, clock=lambda: self.clock)

    def code(self, delta=0, *, seed=None):
        return pyotp.TOTP(seed or self.seed).generate_otp(self.clock // 30 + delta)

    def challenge(self, source="test"):
        return self.auth.verify_password(self.auth.begin("/issues/2026-11-20"), self.username, self.password, source)

    def session(self, source="test"):
        return self.auth.verify_totp(self.challenge(source), self.code(), source)[0]

    def app(self):
        return create_app(DraftWorkflow(self.db, self.output), auth=self.auth,
                          public_host="manage.example.test", signing_key=self.signing)

    def open_password(self, client, next_path="/"):
        response = client.get("/login", query_string={"next": next_path}, base_url=self.host)
        self.assertEqual(response.status_code, 200)
        return response

    def csrf(self, client):
        with client.session_transaction(base_url=self.host) as cookie:
            return cookie["csrf"]

    def post(self, client, path, **fields):
        return client.post(path, data={**fields, "csrf": self.csrf(client)}, base_url=self.host,
                           headers={"Origin": self.host})

    def web_password(self, client, target="/"):
        self.open_password(client, target)
        return self.post(client, "/login", username=self.username, password=self.password)

    def test_setup_and_auth_material(self):
        with self.assertRaisesRegex(AuthError, "已存在"):
            self.auth.setup(self.username, self.password, self.seed, self.code())
        with self.assertRaises(AuthError):
            Auth(self.path, Fernet.generate_key())
        with self.auth.store.connect() as db:
            row = db.execute("SELECT * FROM auth_admin").fetchone()
            self.assertNotIn(self.seed.encode(), row["totp_ciphertext"])
            self.assertNotIn(self.password, row["password_hash"])
            self.assertTrue(row["password_hash"].startswith("$argon2id$"))
        invalid = self.path.parent / "invalid.sqlite3"
        with self.assertRaises(AuthError):
            Auth(invalid, self.key, ready=False).setup("user", self.password, self.seed, "")
        self.assertFalse(invalid.exists())

    def test_password_is_exact_and_recovery_revokes_all(self):
        flow = self.auth.begin("/")
        with self.assertRaisesRegex(AuthError, "不正确"):
            self.auth.verify_password(flow, self.username, self.password.strip(), "test")
        session = self.session()
        pending = self.challenge()
        self.auth.reset_password(self.new_password)
        self.assertFalse(self.auth.authenticated(session))
        self.assertIsNone(self.auth.flow(pending, "totp"))
        self.clock += 30
        flow = self.auth.begin("/")
        pending = self.auth.verify_password(flow, " " + self.username + " ", self.new_password, "test")
        seed = pyotp.random_base32()
        with self.assertRaises(AuthError):
            self.auth.reset_totp(seed, "")
        self.assertIsNotNone(self.auth.flow(pending, "totp"))
        self.auth.reset_totp(seed, self.code(seed=seed))
        self.assertIsNone(self.auth.flow(pending, "totp"))
        self.clock += 30
        pending = self.auth.verify_password(self.auth.begin("/"), self.username, self.new_password, "test")
        active, _ = self.auth.verify_totp(pending, self.code(seed=seed), "test")
        self.assertTrue(self.auth.authenticated(active))

    def test_totp_boundaries_replay_and_concurrent_use(self):
        self.clock += 30
        flows = [self.challenge(source) for source in ("tab-1", "tab-2")]
        code = self.code(-1)
        barrier = Barrier(2)

        def submit(flow, source):
            barrier.wait(timeout=5)
            try:
                return self.auth.verify_totp(flow, code, source)
            except AuthError as error:
                return error.status

        with ThreadPoolExecutor(2) as executor:
            outcomes = list(executor.map(submit, flows, ("tab-1", "tab-2")))
        self.assertEqual(sum(isinstance(value, tuple) for value in outcomes), 1)
        self.assertIn(422, outcomes)
        latest, _ = self.auth.verify_totp(self.challenge(), self.code(1), "test")
        self.assertTrue(self.auth.authenticated(latest))
        with self.assertRaises(AuthError):
            self.auth.verify_totp(self.challenge(), self.code(2), "test")
        with self.assertRaises(AuthError):
            self.auth.verify_totp(self.challenge(), self.code(), "test")

    def test_fullwidth_leading_zero_and_expired_challenge(self):
        while not self.code().startswith("0"):
            self.clock += 30
        handle = self.challenge()
        fullwidth = self.code().translate(str.maketrans("0123456789", "０１２３４５６７８９"))
        session, target = self.auth.verify_totp(handle, fullwidth, "test")
        self.assertEqual(target, "/issues/2026-11-20")
        self.assertTrue(self.auth.authenticated(session))
        expired = self.challenge()
        self.clock += 300
        with self.assertRaises(AuthError) as error:
            self.auth.verify_totp(expired, self.code(), "test")
        self.assertEqual(error.exception.status, 410)
        self.auth.begin("/")
        with self.auth.store.connect() as db:
            self.assertIsNone(db.execute("SELECT 1 FROM auth_flow WHERE handle_hash = ?", (digest(expired),)).fetchone())
        challenge = self.challenge()
        valid = {self.code(offset) for offset in (-1, 0, 1)}
        wrong = next(f"{value:06d}" for value in range(4) if f"{value:06d}" not in valid)
        for expected in (422, 422, 422, 422, 410):
            with self.assertRaises(AuthError) as error:
                self.auth.verify_totp(challenge, wrong, "test")
            self.assertEqual(error.exception.status, expected)
        self.assertIsNone(self.auth.flow(challenge, "totp"))
        replacement = self.challenge()
        with self.assertRaises(AuthError) as error:
            self.auth.verify_totp(replacement, self.code(), "test")
        self.assertEqual(error.exception.status, 429)

    def test_session_restarts_idle_lifetime_and_logout(self):
        first = self.session()
        other_process = Auth(self.path, self.key, clock=lambda: self.clock)
        self.assertTrue(other_process.authenticated(first))
        self.clock += SESSION_IDLE - 1
        self.assertTrue(other_process.authenticated(first))
        self.clock += 1
        self.assertFalse(self.auth.authenticated(first, activity=True))
        active = self.session()
        now = self.clock
        while self.clock + 900 < now + SESSION_MAX:
            self.clock += 900
            self.assertTrue(self.auth.authenticated(active, activity=True))
        self.clock = now + SESSION_MAX
        self.assertFalse(self.auth.authenticated(active))
        logout = self.session()
        self.clock += 30
        another = self.session()
        self.auth.logout(logout)
        self.assertFalse(other_process.authenticated(logout))
        self.assertTrue(other_process.authenticated(another))

    def test_throttling_and_parallel_slots(self):
        processing = Barrier(3)
        release = Event()
        from ai_signal.auth import PASSWORDS

        class Held:
            def verify(self, *args):
                processing.wait(timeout=5)
                if not release.wait(timeout=5):
                    raise AssertionError("test did not release hashing slots")
                return PASSWORDS.verify(*args)

        flows = [self.auth.begin("/") for _ in range(3)]
        with patch("ai_signal.auth.PASSWORDS", Held()), ThreadPoolExecutor(2) as executor:
            tasks = [executor.submit(self.auth.verify_password, flow, "unknown", "wrong", "test")
                     for flow in flows[:2]]
            try:
                processing.wait(timeout=5)
                with self.assertRaises(AuthError) as error:
                    self.auth.verify_password(flows[2], self.username, self.password, "test")
                self.assertEqual(error.exception.status, 429)
            finally:
                release.set()
            for task in tasks:
                with self.assertRaises(AuthError) as error:
                    task.result(timeout=5)
                self.assertEqual(error.exception.status, 422)
        for _ in range(3):
            with self.assertRaises(AuthError):
                self.auth.verify_password(flows[2], self.username, "wrong", "test")
        with self.assertRaises(AuthError) as error:
            self.auth.verify_password(flows[2], self.username, self.password, "test")
        self.assertEqual((error.exception.status, error.exception.retry), (429, 1))
        self.clock += 900
        self.assertIsNotNone(self.challenge())

    def test_origin_csrf_and_cookie_rotation(self):
        app = self.app()
        with app.test_client() as client:
            self.assertEqual(client.get("/login", base_url="http://manage.example.test").status_code, 400)
            self.assertEqual(client.get("/login", base_url="https://other.example.test").status_code, 400)
            early = client.post("/login/verify", base_url=self.host, headers={"Origin": self.host})
            self.assertEqual(early.status_code, 403)
            self.assertNotIn(b'id="as-verify-form"', early.data)
            response = self.open_password(client)
            cookie = response.headers["Set-Cookie"]
            for flag in ("__Host-ai_signal_workbench=", "Secure", "HttpOnly", "SameSite=Strict", "Path=/"):
                self.assertIn(flag, cookie)
            self.assertNotIn("Domain=", cookie)
            self.assertIn("frame-ancestors 'none'", response.headers["Content-Security-Policy"])
            self.assertEqual(response.headers["Cache-Control"], "no-store")
            before = self.csrf(client)
            for origin in ("null", "https://other.example.test", ""):
                response = client.post("/login", data={"csrf": before}, base_url=self.host,
                                       headers={"Origin": origin} if origin else {})
                self.assertEqual(response.status_code, 403)
            self.assertEqual(client.post("/login", data={"csrf": "wrong"}, base_url=self.host,
                                         headers={"Origin": self.host}).status_code, 403)
            response = client.post("/login", data={"csrf": before, "username": self.username, "password": self.password},
                                   base_url=self.host, headers={"Referer": self.host + "/login"})
            self.assertEqual(response.location, "/login/verify")
            pending = self.csrf(client)
            self.assertNotEqual(before, pending)
            self.assertEqual(self.post(client, "/login/verify", code=self.code()).status_code, 303)
            self.assertNotEqual(pending, self.csrf(client))
            self.assertEqual(client.get("/auth/session", base_url=self.host).status_code, 204)
            self.assertEqual(self.post(client, "/logout").status_code, 303)
            self.assertEqual(client.get("/auth/session", base_url=self.host).status_code, 401)

    def test_return_allowlist_stale_drafts_and_back(self):
        app = self.app()
        for target, expected in [
            ("/issues/2026-11-20?q=2026&ignored=1", "/issues/2026-11-20?q=2026"),
            ("/issues?status=ready&q=11", "/issues?q=11&status=ready"),
            ("/issues/2026-11-20/preview?version=17", "/"),
            ("//other.example.test", "/"),
            ("/%2fother.example.test", "/"),
            ("/issues/2026-11-20/retry", "/"),
            ("/issues/2026-11-20/status", "/"),
            ("/issues/2026-11-20/preview?version=-5", "/"),
            ("https://other.example.test/", "/"),
        ]:
            with self.subTest(target=target), app.test_client() as client:
                self.clock += 30
                self.web_password(client, target)
                self.assertIn("back=1", self.post(client, "/login/back").location)
                self.assertEqual(client.get("/login/verify", base_url=self.host).status_code, 303)
                self.web_password(client, target)
                self.assertEqual(self.post(client, "/login/verify", code=self.code()).location, expected)

    def test_all_admin_endpoints_default_deny(self):
        app = self.app()
        excluded = {"login", "verify_login", "back_to_login", "favicon"}
        for mode in ("anonymous", "password", "authenticated", "expired"):
            with self.subTest(mode=mode), app.test_client() as client:
                self.clock += 30
                if mode != "anonymous":
                    self.web_password(client)
                if mode in ("authenticated", "expired"):
                    self.post(client, "/login/verify", code=self.code())
                if mode == "expired":
                    self.clock += SESSION_IDLE
                rules = list(app.url_map.iter_rules())
                for rule, method in product(rules, ("GET", "HEAD", "POST")):
                    if rule.endpoint in excluded or method not in rule.methods:
                        continue
                    values = dict(rule.defaults or {})
                    values.update({"edition": "2026-11-20", "source_id": 17, "action": "test",
                                   "filename": "workbench.js"})
                    path = re.sub(r"<(?:[^:<>]+:)?([^<>]+)>", lambda match: str(values[match[1]]), rule.rule)
                    with self.subTest(path=path, method=method):
                        result = client.open(path, method=method, base_url=self.host,
                                             headers={"X-AISignal-Request": "background", "Origin": self.host})
                        if mode == "authenticated":
                            self.assertNotEqual(result.status_code, 401)
                            if method == "POST":
                                self.assertEqual(result.status_code, 403)
                        else:
                            self.assertEqual(result.status_code, 401)
                            if method != "HEAD":
                                self.assertEqual(result.json["error"], "auth_required")
                        result.close()
        anonymous = app.test_client()
        for path in ("/assets/auth.css", "/assets/auth.js", "/login"):
            response = anonymous.get(path, base_url=self.host)
            self.assertEqual(response.status_code, 200)
            response.close()
        content = self.open_password(anonymous).data
        for value in (b"data-page=", b"aisignal-demo", self.password.encode(), self.seed.encode()):
            self.assertNotIn(value, content)

    def test_public_delete_requires_session_origin_and_csrf(self):
        from datetime import date
        from test_publish import make_candidates, make_draft
        app = self.app()
        flow = DraftWorkflow(self.db, self.output)
        day = date(2026, 11, 20)
        with (patch("ai_signal.production.collect", side_effect=make_candidates),
              patch("ai_signal.production.analyze", side_effect=make_draft)):
            flow.run_task(day)
        url = f"/issues/{day}/delete"
        with app.test_client() as client:
            self.assertEqual(client.post(url, base_url=self.host).status_code, 303)
            self.web_password(client, url)
            self.assertEqual(client.get(url, base_url=self.host).status_code, 302)
            self.post(client, "/login/verify", code=self.code())
            confirm = client.get(url, base_url=self.host)
            token = re.search(rb'name="confirmation" value="([^"]+)"', confirm.data)[1].decode()
            self.assertEqual(client.post(url, base_url=self.host, data={"confirmation": token},
                                         headers={"Origin": self.host}).status_code, 403)
            self.assertEqual(client.post(url, base_url=self.host, data={
                "csrf": self.csrf(client), "confirmation": token,
            }, headers={"Origin": "https://unrelated.example.test"}).status_code, 403)
            self.assertEqual(self.post(client, url, confirmation=token).status_code, 303)
            self.assertEqual(client.get(url, base_url=self.host).status_code, 404)

    def test_background_requests_never_renew_session(self):
        app = self.app()
        with app.test_client() as client:
            self.web_password(client)
            self.post(client, "/login/verify", code=self.code())
            self.clock += SESSION_IDLE - 1
            for path in ("/auth/session", "/issues/calendar", "/assets/workbench.css", "/issues/2026-11-20/status"):
                client.get(path, base_url=self.host).close()
            client.get("/", headers={"X-AISignal-Request": "background"}, base_url=self.host)
            self.clock += 1
            self.assertEqual(client.get("/auth/session", base_url=self.host).status_code, 401)
            self.web_password(client)
            self.post(client, "/login/verify", code=self.code())
            self.clock += SESSION_IDLE - 1
            self.assertEqual(client.get("/issues", base_url=self.host).status_code, 200)
            self.clock += 1
            self.assertEqual(client.get("/auth/session", base_url=self.host).status_code, 204)

    def test_production_configuration_fails_closed(self):
        private = self.root / "private"
        _private_directory(private, create=True)
        enc, signing = private / "totp", private / "session"
        for path, data in ((enc, self.key), (signing, self.signing.encode())):
            with path.open("wb") as stream:
                stream.write(data)
            path.chmod(0o600)
        args = (self.db, self.output, self.path, enc, signing, "manage.example.test")
        self.assertEqual(public_app(*args).config["SECRET_KEY"], self.signing)
        with self.assertRaises(AuthError):
            public_app(*args[:-2], enc, args[-1])
        with self.assertRaises(AuthError):
            public_app(*args[:-1], "http://localhost:1234")
        signing.unlink()
        with self.assertRaises(AuthError):
            public_app(*args)
