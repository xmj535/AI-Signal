"""SQLite-backed news subscriptions and per-database settings identity."""
import re
from datetime import UTC, datetime
from urllib.parse import urlsplit, urlunsplit
from uuid import uuid4

from .brief import read_source, required_text, utc_text
from .news_collection import FeedSource, NEWS_CATEGORIES, load_sources


class SettingsError(ValueError):
    def __init__(self, message, *, code="invalid", status=422):
        super().__init__(message)
        self.code = code
        self.status = status


def conflict():
    return SettingsError("配置已变更，请刷新后重试。", code="conflict", status=409)


def normalize_url(value):
    try:
        if not value or len(value) > 1000 or re.search(r"[\s\x00-\x1f\x7f<>\\#]", value):
            raise ValueError
        url = urlsplit(value)
        host = url.hostname
        if url.scheme not in ("https", "http") or not host or url.username is not None:
            raise ValueError
        if ":" in host:
            from ipaddress import IPv6Address
            host = f"[{IPv6Address(host)}]"
        else:
            host = host.encode("idna").decode("ascii")
            if not re.fullmatch(r"[a-z0-9.-]+", host, re.I):
                raise ValueError
        port = url.port
        if port == 0:
            raise ValueError
        default = 443 if url.scheme == "https" else 80
    except (UnicodeError, ValueError):
        raise SettingsError("请输入有效的 HTTP 或 HTTPS 订阅地址。", code="format") from None
    authority = host.lower() if port in (None, default) else f"{host.lower()}:{port}"
    normalized = urlunsplit((url.scheme, authority, url.path or "/", url.query, ""))
    return normalized + ("?" if not url.query and value.endswith("?") else "")


def fields(category, name, url):
    if category not in NEWS_CATEGORIES:
        raise SettingsError("请选择新闻栏目。")
    try:
        name = required_text(name, "订阅源名称")
    except ValueError:
        raise SettingsError("名称应为 1–80 个字符的有效文本。", code="source_name") from None
    if len(name) > 80:
        raise SettingsError("名称应为 1–80 个字符。")
    try:
        source = read_source({"name": name, "url": url}, "订阅源")
    except ValueError:
        raise SettingsError("请输入有效的 HTTP 或 HTTPS 订阅地址。", code="format") from None
    return category, source.name, source.url, normalize_url(source.url)


def initialize_settings(db):
    db.execute("""CREATE TABLE IF NOT EXISTS settings_instance (
        id INTEGER PRIMARY KEY CHECK (id = 1), identity TEXT NOT NULL
    )""")
    db.execute("""CREATE TABLE IF NOT EXISTS news_sources (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        category TEXT NOT NULL CHECK (category IN ('politics', 'technology')),
        name TEXT NOT NULL, url TEXT NOT NULL, url_key TEXT NOT NULL,
        enabled INTEGER NOT NULL DEFAULT 1 CHECK (enabled IN (0,1)),
        updated_as_published INTEGER NOT NULL DEFAULT 0 CHECK (updated_as_published IN (0,1)),
        revision INTEGER NOT NULL DEFAULT 1,
        last_check_status TEXT, last_checked_at_utc TEXT, active_check TEXT,
        UNIQUE (category, url_key)
    )""")
    if db.execute("SELECT 1 FROM settings_instance WHERE id=1").fetchone():
        return
    for source in load_sources():
        db.execute("""INSERT INTO news_sources(category,name,url,url_key,updated_as_published)
                      VALUES (?,?,?,?,?)""",
                   (source.category, source.name, source.url, normalize_url(source.url), source.updated_as_published))
    db.execute("INSERT INTO settings_instance VALUES (1,?)", (uuid4().hex,))


def identity(db):
    return db.execute("SELECT identity FROM settings_instance WHERE id=1").fetchone()[0]


def rows(db):
    return db.execute("SELECT * FROM news_sources ORDER BY id").fetchall()


def enabled_sources(db):
    return [FeedSource(row["category"], row["name"], row["url"], bool(row["updated_as_published"]))
            for row in rows(db) if row["enabled"]]


def source_at(db, source_id, revision):
    row = db.execute("SELECT * FROM news_sources WHERE id=?", (source_id,)).fetchone()
    if row is None or row["revision"] != revision:
        raise conflict()
    return row


def require_unique(db, values, source_id=0):
    category, name, _, url_key = values
    if db.execute("SELECT 1 FROM news_sources WHERE category=? AND url_key=? AND id!=?",
                  (category, url_key, source_id)).fetchone():
        raise SettingsError("该栏目已配置这个订阅地址。", code="duplicate")
    if db.execute("SELECT 1 FROM news_sources WHERE category=? AND name=? AND id!=?",
                  (category, name, source_id)).fetchone():
        raise SettingsError("该栏目已配置同名新闻源，请使用不同名称。", code="duplicate_name")


def preserve_enabled(db, row):
    if row["enabled"] and db.execute(
        "SELECT count(*) FROM news_sources WHERE category=? AND enabled=1", (row["category"],)
    ).fetchone()[0] <= 1:
        raise SettingsError("每个栏目至少保留一个启用的新闻源。", code="last_enabled")


def save_source(db, values, source_id=None, revision=None, check=None):
    category, name, url, key = values
    with db:
        db.execute("BEGIN IMMEDIATE")
        row = source_at(db, source_id, revision) if source_id is not None else None
        require_unique(db, values, source_id or 0)
        if row and row["category"] != category:
            preserve_enabled(db, row)
        timestamp = utc_text(datetime.now(UTC)) if check else None
        if row is None:
            inserted = db.execute("""INSERT INTO news_sources(category,name,url,url_key,last_check_status,last_checked_at_utc)
                          VALUES (?,?,?,?,?,?)""", (category, name, url, key, check, timestamp))
            source_id = inserted.lastrowid
        else:
            same = row["url_key"] == key
            db.execute("""UPDATE news_sources SET category=?,name=?,url=?,url_key=?,updated_as_published=?,
                          last_check_status=?,last_checked_at_utc=?,revision=revision+1,active_check=NULL WHERE id=?""",
                       (category, name, url, key, row["updated_as_published"] if same else 0,
                        check or (row["last_check_status"] if same else None),
                        timestamp or (row["last_checked_at_utc"] if same else None), source_id))

    return source_id


def change_source(db, source_id, revision, *, enabled=None):
    with db:
        db.execute("BEGIN IMMEDIATE")
        row = source_at(db, source_id, revision)
        if not enabled:
            preserve_enabled(db, row)
        if enabled is None:
            db.execute("DELETE FROM news_sources WHERE id=?", (source_id,))
        elif bool(row["enabled"]) != enabled:
            if enabled:
                require_unique(db, (row["category"], row["name"], row["url"], row["url_key"]), source_id)
            db.execute("UPDATE news_sources SET enabled=?,revision=revision+1,active_check=NULL WHERE id=?",
                       (enabled, source_id))


def begin_check(db, source_id, revision):
    marker = uuid4().hex
    with db:
        db.execute("BEGIN IMMEDIATE")
        row = source_at(db, source_id, revision)
        db.execute("UPDATE news_sources SET active_check=? WHERE id=?", (marker, source_id))
    return row["url"], marker


def finish_check(db, source_id, revision, marker, outcome):
    with db:
        updated = db.execute("""UPDATE news_sources SET last_check_status=?,last_checked_at_utc=?,active_check=NULL
                                WHERE id=? AND revision=? AND active_check=?""",
                             (outcome, utc_text(datetime.now(UTC)), source_id, revision, marker))
        if not updated.rowcount:
            raise conflict()
