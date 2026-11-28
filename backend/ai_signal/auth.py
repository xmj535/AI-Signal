"""Workbench authentication and local account maintenance."""
import argparse
from getpass import GetPassWarning, getpass
from hashlib import sha256
import logging
import re
from secrets import compare_digest, token_urlsafe
import sqlite3
import sys
from threading import BoundedSemaphore
import time
import warnings

from argon2 import PasswordHasher, Type, extract_parameters
from argon2.exceptions import InvalidHashError, VerificationError
from cryptography.fernet import Fernet, InvalidToken
import pyotp

from .auth_storage import AuthStore
from .credentials import _validate_private, CredentialStorageError


FLOW_SECONDS = 300
SESSION_IDLE = 1800
SESSION_MAX = 43200
ACTIVITY_INTERVAL = 30
RATE_WINDOW = 900
MAX_RATE_KEYS = 4096
MAX_FLOWS = 4096
SEED_PREFIX = b"ai-signal:workbench:totp:v1:"
PASSWORDS = PasswordHasher(time_cost=2, memory_cost=19456, parallelism=1, type=Type.ID)
HASH_SLOTS = BoundedSemaphore(2)
LOG = logging.getLogger(__name__)


class AuthError(ValueError):
    def __init__(self, message, *, status=400, retry=0):
        super().__init__(message)
        self.status = status
        self.retry = retry


def digest(value):
    return sha256(value.encode()).hexdigest()


def account_name(value):
    value = value.strip()
    if not re.fullmatch(r"[\w.@+-]{1,64}", value):
        raise AuthError("账号须为 1 至 64 个字母、数字或常用账号符号。")
    return value


def password_input(value, *, new=False):
    return (15 if new else 1) <= len(value) <= 128 and len(value.encode()) <= 512


def code_input(value):
    return value.translate(str.maketrans("０１２３４５６７８９", "0123456789")).strip()


def matching_step(seed, code, now):
    if not re.fullmatch(r"[0-9]{6}", code):
        return None
    totp = pyotp.TOTP(seed)
    current = now // 30
    for step in (current, current - 1, current + 1):
        if step >= 0 and compare_digest(totp.generate_otp(step), code):
            return step
    return None


def private_key(path):
    try:
        _validate_private(path, directory=False)
        if path.stat().st_size > 256:
            raise ValueError
        return path.read_bytes().strip()
    except (OSError, ValueError, CredentialStorageError) as error:
        raise AuthError("认证密钥文件不可读或权限不合要求。") from error


class Auth:
    def __init__(self, path, encryption_key, *, clock=time.time, ready=True):
        self.store = AuthStore(path)
        self.clock = clock
        try:
            self.cipher = Fernet(encryption_key)
            if ready:
                admin = self.store.validate()
                if admin is None:
                    raise ValueError
                params = extract_parameters(admin["password_hash"])
                if params.type != Type.ID:
                    raise ValueError
                pyotp.TOTP(self.seed(admin)).generate_otp(0)
                self.dummy_hash = PASSWORDS.hash(token_urlsafe(32))
        except (OSError, sqlite3.Error, CredentialStorageError, InvalidHashError,
                InvalidToken, ValueError) as error:
            raise AuthError("认证库、密码哈希或验证器密钥不可用。") from error

    def now(self):
        return int(self.clock())

    def seed(self, admin):
        value = self.cipher.decrypt(admin["totp_ciphertext"])
        if not value.startswith(SEED_PREFIX):
            raise InvalidToken
        seed = value[len(SEED_PREFIX):].decode("ascii")
        if not re.fullmatch(r"[A-Z2-7]{32}", seed):
            raise InvalidToken
        return seed

    def setup(self, username, password, seed, code):
        now = self.now()
        username = account_name(username)
        hashed = self.new_password(password)
        ciphertext, step = self.bind(seed, code, now)
        try:
            self.store.initialize((username, hashed, ciphertext, step, now))
        except FileExistsError as error:
            raise AuthError("认证库已存在，请使用恢复命令。") from error
        LOG.info("auth.init")

    @staticmethod
    def new_password(password):
        if not password_input(password, new=True):
            raise AuthError("密码须为 15 至 128 个字符。")
        return PASSWORDS.hash(password)

    def bind(self, seed, code, now):
        if not re.fullmatch(r"[A-Z2-7]{32}", seed):
            raise AuthError("验证器绑定材料无效。")
        step = matching_step(seed, code_input(code), now)
        if step is None:
            raise AuthError("动态码无效，未更改验证器。")
        return self.cipher.encrypt(SEED_PREFIX + seed.encode("ascii")), step

    def reset_password(self, password):
        self._recover("password_hash = ?", (self.new_password(password),), "reset_password")

    def reset_totp(self, seed, code):
        ciphertext, step = self.bind(seed, code, self.now())
        self._recover("totp_ciphertext = ?, last_totp_step = ?", (ciphertext, step), "reset_totp")

    def _recover(self, fields, values, event):
        with self.store.connect(write=True) as db:
            updated = db.execute(f"""UPDATE auth_admin SET {fields}, auth_version = auth_version + 1,
                    updated_at = ? WHERE id = 1""", (*values, self.now()))
            if updated.rowcount != 1:
                raise AuthError("认证库中没有管理员。")
            for table in ("auth_session", "auth_flow", "auth_rate_limit"):
                db.execute(f"DELETE FROM {table}")
        LOG.info("auth.%s", event)

    @staticmethod
    def prune(db, now):
        db.execute("DELETE FROM auth_flow WHERE expires_at <= ?", (now,))
        db.execute("DELETE FROM auth_session WHERE expires_at <= ?", (now,))
        db.execute("DELETE FROM auth_session WHERE last_active_at <= ? OR revoked_at IS NOT NULL",
                   (now - SESSION_IDLE,))
        db.execute("DELETE FROM auth_rate_limit WHERE window_start <= ?", (now - RATE_WINDOW,))

    def begin(self, return_path, *, discard=None):
        handle = token_urlsafe(32)
        now = self.now()
        with self.store.connect(write=True) as db:
            self.prune(db, now)
            if discard:
                db.execute("DELETE FROM auth_flow WHERE handle_hash = ? AND phase = 'password'", (digest(discard),))
            if db.execute("SELECT COUNT(*) FROM auth_flow").fetchone()[0] >= MAX_FLOWS:
                raise self.limited(60)
            db.execute("""INSERT INTO auth_flow (handle_hash, phase, return_path, expires_at)
                          VALUES (?, 'password', ?, ?)""",
                       (digest(handle), return_path, now + FLOW_SECONDS))
        return handle

    def flow(self, handle, phase, *, db=None, now=None):
        if not handle:
            return None
        if db is None:
            with self.store.connect() as connection:
                return self.flow(handle, phase, db=connection)
        return db.execute("""SELECT * FROM auth_flow WHERE handle_hash = ? AND phase = ?
            AND expires_at > ? AND (phase = 'password' OR
                auth_version = (SELECT auth_version FROM auth_admin WHERE id = 1))""",
            (digest(handle), phase, self.now() if now is None else now)).fetchone()

    def back(self, handle):
        with self.store.connect(write=True) as db:
            flow = self.flow(handle, "totp", db=db)
            if flow is None:
                return None
            db.execute("DELETE FROM auth_flow WHERE handle_hash = ?", (digest(handle),))
            return flow["return_path"]

    def flow_target(self, handle):
        """Recover only the destination of an expired flow, never its authority."""
        if handle:
            with self.store.connect() as db:
                row = db.execute("SELECT return_path FROM auth_flow WHERE handle_hash = ?",
                                 (digest(handle),)).fetchone()
                if row is not None:
                    return row["return_path"]
        return "/"

    @staticmethod
    def limited(seconds):
        LOG.info("auth.rate_limit")
        return AuthError("尝试次数过多，请稍后再试。", status=429, retry=max(1, min(60, seconds)))

    def reserve(self, db, kind, source, now):
        keys = ((f"{kind}_source", digest(source), 5), (f"{kind}_account", digest("admin"), 10))
        entries = []
        for scope, key, threshold in keys:
            row = db.execute("""SELECT failures, retry_after FROM auth_rate_limit
                                WHERE scope = ? AND key_hash = ?""", (scope, key)).fetchone()
            if row is not None and row["retry_after"] > now:
                raise self.limited(row["retry_after"] - now)
            entries.append((scope, key, threshold, row))
        count = db.execute("SELECT COUNT(*) FROM auth_rate_limit").fetchone()[0]
        if count + sum(row is None for _, _, _, row in entries) > MAX_RATE_KEYS:
            raise self.limited(60)
        for scope, key, threshold, row in entries:
            failures = (row["failures"] if row else 0) + 1
            delay = min(60, 2 ** min(6, failures - threshold)) if failures >= threshold else 0
            db.execute("""INSERT INTO auth_rate_limit VALUES (?, ?, ?, ?, ?)
                ON CONFLICT (scope, key_hash) DO UPDATE SET window_start = excluded.window_start,
                    failures = excluded.failures, retry_after = excluded.retry_after""",
                (scope, key, now, failures, now + delay))

    @staticmethod
    def clear_rate(db, kind, source):
        db.execute("DELETE FROM auth_rate_limit WHERE (scope = ? AND key_hash = ?) OR scope = ?",
                   (f"{kind}_source", digest(source), f"{kind}_account"))

    @staticmethod
    def expired():
        return AuthError("验证已过期，请重新登录。", status=410)

    def verify_password(self, handle, username, password, source):
        if not HASH_SLOTS.acquire(blocking=False):
            raise self.limited(1)
        try:
            now = self.now()
            with self.store.connect(write=True) as db:
                self.prune(db, now)
                flow = self.flow(handle, "password", db=db, now=now)
                if flow is None:
                    raise self.expired()
                admin = db.execute("SELECT * FROM auth_admin WHERE id = 1").fetchone()
                self.reserve(db, "password", source, now)
            try:
                name = account_name(username)
                selected = compare_digest(name.encode(), admin["username"].encode())
            except AuthError:
                selected = False
            valid_input = password_input(password)
            try:
                accepted = PASSWORDS.verify(admin["password_hash"] if selected else self.dummy_hash,
                                            password if valid_input else "")
            except (VerificationError, InvalidHashError):
                accepted = False
            if not (accepted and selected and valid_input):
                LOG.info("auth.password_failed")
                raise AuthError("账号或密码不正确，请重试。", status=422)
            upgraded = (PASSWORDS.hash(password) if PASSWORDS.check_needs_rehash(admin["password_hash"])
                        else None)
        finally:
            HASH_SLOTS.release()

        next_handle = token_urlsafe(32)
        with self.store.connect(write=True) as db:
            now = self.now()
            current = db.execute("SELECT auth_version FROM auth_admin WHERE id = 1").fetchone()[0]
            if current != admin["auth_version"] or self.flow(handle, "password", db=db, now=now) is None:
                raise self.expired()
            if upgraded:
                db.execute("UPDATE auth_admin SET password_hash = ? WHERE id = 1", (upgraded,))
            self.clear_rate(db, "password", source)
            db.execute("DELETE FROM auth_flow WHERE handle_hash = ?", (digest(handle),))
            db.execute("""INSERT INTO auth_flow (handle_hash, phase, auth_version, return_path, expires_at)
                          VALUES (?, 'totp', ?, ?, ?)""",
                       (digest(next_handle), current, flow["return_path"], now + FLOW_SECONDS))
        LOG.info("auth.password_verified")
        return next_handle

    def verify_totp(self, handle, code, source):
        code = code_input(code)
        now = self.now()
        session_handle = token_urlsafe(32)
        with self.store.connect(write=True) as db:
            self.prune(db, now)
            flow = self.flow(handle, "totp", db=db, now=now)
            if flow is None:
                raise self.expired()
            self.reserve(db, "totp", source, now)
            admin = db.execute("SELECT * FROM auth_admin WHERE id = 1").fetchone()
            step = matching_step(self.seed(admin), code, now)
            if step is not None and step > admin["last_totp_step"]:
                self.clear_rate(db, "totp", source)
                db.execute("UPDATE auth_admin SET last_totp_step = ? WHERE id = 1", (step,))
                db.execute("DELETE FROM auth_flow WHERE handle_hash = ?", (digest(handle),))
                db.execute("INSERT INTO auth_session VALUES (?, ?, ?, ?, ?, NULL)",
                           (digest(session_handle), admin["auth_version"], now, now, now + SESSION_MAX))
                LOG.info("auth.login")
                return session_handle, flow["return_path"]
            attempts = flow["failed_attempts"] + 1
            if attempts == 5:
                db.execute("DELETE FROM auth_flow WHERE handle_hash = ?", (digest(handle),))
            else:
                db.execute("UPDATE auth_flow SET failed_attempts = ? WHERE handle_hash = ?",
                           (attempts, digest(handle)))
        LOG.info("auth.totp_failed")
        if attempts == 5:
            raise self.expired()
        raise AuthError("动态码无效或已过期，请重试。", status=422)

    def authenticated(self, handle, *, activity=False):
        if not handle:
            return False
        now = self.now()
        key = digest(handle)
        predicate = """handle_hash = ? AND revoked_at IS NULL AND expires_at > ?
            AND last_active_at > ? AND auth_version = (SELECT auth_version FROM auth_admin WHERE id = 1)"""
        params = (key, now, now - SESSION_IDLE)
        with self.store.connect() as db:
            row = db.execute(f"SELECT last_active_at FROM auth_session WHERE {predicate}", params).fetchone()
        if row is None:
            return False
        if activity and row["last_active_at"] <= now - ACTIVITY_INTERVAL:
            with self.store.connect(write=True) as db:
                return db.execute(f"UPDATE auth_session SET last_active_at = MAX(last_active_at, ?) WHERE {predicate}",
                                  (now, *params)).rowcount == 1
        return True

    def logout(self, handle):
        with self.store.connect(write=True) as db:
            db.execute("UPDATE auth_session SET revoked_at = ? WHERE handle_hash = ?", (self.now(), digest(handle)))
        LOG.info("auth.logout")


def auth_main(arguments):
    from pathlib import Path

    parser = argparse.ArgumentParser(prog="python -m ai_signal auth")
    parser.add_argument("action", choices=("init", "reset-password", "reset-totp"))
    parser.add_argument("--auth-db", required=True, type=Path)
    parser.add_argument("--totp-key-file", required=True, type=Path)
    args = parser.parse_args(arguments)
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        parser.error("请在服务账户的交互终端运行认证维护。")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    try:
        if args.action == "init" and args.auth_db.exists():
            raise AuthError("认证库已存在，请使用恢复命令。")
        auth = Auth(args.auth_db, private_key(args.totp_key_file), ready=args.action != "init")
        if args.action == "init":
            username = account_name(input("管理员账号："))
        if args.action != "reset-totp":
            with warnings.catch_warnings():
                warnings.simplefilter("error", GetPassWarning)
                password = getpass("新密码：")
                if not password_input(password, new=True):
                    raise AuthError("密码须为 15 至 128 个字符。")
                if password != getpass("确认密码："):
                    raise AuthError("两次密码不一致。")
        if args.action != "reset-password":
            seed = pyotp.random_base32()
            print(f"验证器手动绑定密钥：{seed}")
            print("选择基于时间，SHA-1、6 位、30 秒。首次登录请使用下一组动态码。")
            code = input("输入验证器当前动态码：")
        if args.action == "init":
            auth.setup(username, password, seed, code)
        elif args.action == "reset-password":
            auth.reset_password(password)
        else:
            auth.reset_totp(seed, code)
    except AuthError as error:
        print(str(error), file=sys.stderr)
        return 1
    except (OSError, sqlite3.Error, CredentialStorageError, EOFError, GetPassWarning, KeyboardInterrupt):
        print("认证维护中止。请核对交互终端和私有文件权限。", file=sys.stderr)
        return 1
    print("管理员认证设置已保存。")
    return 0
