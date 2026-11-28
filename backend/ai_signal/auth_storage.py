"""Private SQLite state for the single workbench administrator."""
from contextlib import contextmanager
import os
import sqlite3

from .credentials import CredentialStorageError, _private_directory, _validate_private


SCHEMA = """
CREATE TABLE auth_admin (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    username TEXT UNIQUE NOT NULL,
    password_hash TEXT NOT NULL,
    totp_ciphertext BLOB NOT NULL,
    auth_version INTEGER NOT NULL DEFAULT 1,
    last_totp_step INTEGER NOT NULL,
    updated_at INTEGER NOT NULL
);
CREATE TABLE auth_flow (
    handle_hash TEXT PRIMARY KEY,
    phase TEXT NOT NULL CHECK (phase IN ('password', 'totp')),
    auth_version INTEGER,
    return_path TEXT NOT NULL,
    expires_at INTEGER NOT NULL,
    failed_attempts INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX auth_flow_expiry ON auth_flow(expires_at);
CREATE TABLE auth_session (
    handle_hash TEXT PRIMARY KEY,
    auth_version INTEGER NOT NULL,
    created_at INTEGER NOT NULL,
    last_active_at INTEGER NOT NULL,
    expires_at INTEGER NOT NULL,
    revoked_at INTEGER
);
CREATE INDEX auth_session_expiry ON auth_session(expires_at);
CREATE TABLE auth_rate_limit (
    scope TEXT NOT NULL,
    key_hash TEXT NOT NULL,
    window_start INTEGER NOT NULL,
    failures INTEGER NOT NULL,
    retry_after INTEGER NOT NULL,
    PRIMARY KEY(scope, key_hash)
);
CREATE INDEX auth_rate_expiry ON auth_rate_limit(window_start);
"""


class AuthStore:
    def __init__(self, path):
        self.path = path.absolute()

    @contextmanager
    def connect(self, *, write=False):
        # Open existing databases in rw mode so a missing mount cannot create a new account.
        try:
            _validate_private(self.path, directory=False)
        except OSError as error:
            raise CredentialStorageError() from error
        db = sqlite3.connect(f"{self.path.as_uri()}?mode=rw", uri=True, timeout=3,
                             isolation_level=None)
        db.row_factory = sqlite3.Row
        try:
            if write:
                db.execute("BEGIN IMMEDIATE")
            yield db
            if write:
                db.commit()
        finally:
            db.close()

    def initialize(self, account):
        _private_directory(self.path.parent, create=True)
        # O_EXCL prevents a second initializer from overwriting an existing database.
        fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        os.close(fd)
        try:
            _validate_private(self.path, directory=False)
            with self.connect(write=True) as db:
                for statement in SCHEMA.strip().split(";"):
                    if statement.strip():
                        db.execute(statement)
                db.execute("""INSERT INTO auth_admin
                    (id, username, password_hash, totp_ciphertext, last_totp_step, updated_at)
                    VALUES (1, ?, ?, ?, ?, ?)""", account)
        except BaseException:
            self.path.unlink(missing_ok=True)
            raise

    def validate(self):
        _private_directory(self.path.parent, create=False)
        with self.connect() as db:
            return db.execute("SELECT * FROM auth_admin WHERE id = 1").fetchone()
