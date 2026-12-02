import sqlite3
from collections import Counter, defaultdict
from dataclasses import asdict
from datetime import UTC, date, datetime, timedelta

from .brief import Item, Window, utc_text
from .collection_settings import initialize_settings
from .github_history import CONFLICT, GitHubHistoryUnavailable, RecentGitHub, repository_id, repository_url


ITEM_DISPLAY_COLUMNS = {
    "github_group": "TEXT",
    "in_latest": "INTEGER NOT NULL DEFAULT 1",
    "limitations": "TEXT",
    "background": "TEXT",
}

TASK_ACTION_COLUMNS = {
    "pending_action": "TEXT CHECK (pending_action IN ('start', 'retry', 'regenerate'))",
    "action_claimed": "INTEGER NOT NULL DEFAULT 0 CHECK (action_claimed IN (0, 1))",
    "recollect_on_claim": "INTEGER NOT NULL DEFAULT 0 CHECK (recollect_on_claim IN (0, 1))",
    "automatic_status": "TEXT CHECK (automatic_status IN ('running', 'failed', 'interrupted', 'published'))",
    "automatic_stage": "TEXT",
    "automatic_backup": "TEXT CHECK (automatic_backup IN ('queued', 'running', 'failed', 'complete'))",
    "restore_hold": "INTEGER NOT NULL DEFAULT 0 CHECK (restore_hold IN (0, 1))",
    "requested_model": "TEXT",
    "explicit_model": "INTEGER NOT NULL DEFAULT 0 CHECK (explicit_model IN (0, 1))",
}

TASK_CAN_RESUME = """((pending_action IS NOT NULL OR status = 'running') AND automatic_status IS NULL)
                    OR automatic_status = 'running' OR automatic_backup = 'running'"""
APPROVAL_CAN_RESUME = """status IN ('queued', 'running') OR backup_status IN ('queued', 'running')"""


SCHEMA = """
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS editions (
    edition_date TEXT PRIMARY KEY NOT NULL,
    window_start_utc TEXT NOT NULL,
    window_end_utc TEXT NOT NULL,
    prepared_at_utc TEXT NOT NULL,
    published_at_utc TEXT
);

CREATE TABLE IF NOT EXISTS items (
    id INTEGER PRIMARY KEY,
    edition_date TEXT NOT NULL REFERENCES editions(edition_date),
    section TEXT NOT NULL,
    position INTEGER NOT NULL,
    dedupe_key TEXT NOT NULL,
    title TEXT NOT NULL,
    fact TEXT NOT NULL,
    analysis TEXT NOT NULL,
    unconfirmed TEXT,
    audience TEXT,
    stars_count INTEGER,
    UNIQUE (edition_date, section, position),
    UNIQUE (edition_date, dedupe_key)
);

CREATE TABLE IF NOT EXISTS item_sources (
    id INTEGER PRIMARY KEY,
    item_id INTEGER NOT NULL REFERENCES items(id),
    url TEXT NOT NULL,
    normalized_url TEXT NOT NULL,
    name TEXT NOT NULL,
    source_time_utc TEXT,
    UNIQUE (item_id, normalized_url)
);

CREATE TABLE IF NOT EXISTS section_status (
    edition_date TEXT NOT NULL REFERENCES editions(edition_date),
    section TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('ok', 'empty')),
    reason TEXT,
    detail TEXT,
    item_count INTEGER NOT NULL,
    PRIMARY KEY (edition_date, section)
);

CREATE TABLE IF NOT EXISTS runs (
    run_id INTEGER PRIMARY KEY,
    edition_date TEXT NOT NULL,
    started_at_utc TEXT NOT NULL,
    finished_at_utc TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('success', 'failed')),
    failure_stage TEXT,
    error TEXT
);

CREATE TABLE IF NOT EXISTS production_tasks (
    edition_date TEXT PRIMARY KEY NOT NULL,
    initiated_by TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('queued', 'running', 'ready_for_review', 'failed', 'interrupted')),
    current_stage TEXT CHECK (current_stage IN ('collect', 'analyze', 'validate')),
    created_at_utc TEXT NOT NULL,
    updated_at_utc TEXT NOT NULL,
    finished_at_utc TEXT,
    error TEXT,
    draft_version INTEGER NOT NULL DEFAULT 0,
    collect_attempt_id INTEGER REFERENCES production_attempts(id),
    analyze_attempt_id INTEGER REFERENCES production_attempts(id),
    validate_attempt_id INTEGER REFERENCES production_attempts(id)
);

CREATE TABLE IF NOT EXISTS production_attempts (
    id INTEGER PRIMARY KEY,
    edition_date TEXT NOT NULL REFERENCES production_tasks(edition_date),
    stage TEXT NOT NULL CHECK (stage IN ('collect', 'analyze', 'validate')),
    attempt_number INTEGER NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('running', 'success', 'reused', 'failed', 'interrupted')),
    started_at_utc TEXT NOT NULL,
    finished_at_utc TEXT,
    artifact_path TEXT NOT NULL,
    input_sha256 TEXT,
    sha256 TEXT,
    summary_json TEXT,
    error TEXT,
    publication_token TEXT,
    UNIQUE (edition_date, stage, attempt_number)
);

CREATE TABLE IF NOT EXISTS publication_approvals (
    edition_date TEXT NOT NULL REFERENCES production_tasks(edition_date),
    version INTEGER NOT NULL CHECK (version > 0),
    candidates_sha256 TEXT NOT NULL,
    analysis_sha256 TEXT NOT NULL,
    validation_sha256 TEXT NOT NULL,
    approved_at_utc TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('queued', 'running', 'failed', 'published')),
    started_at_utc TEXT,
    finished_at_utc TEXT,
    published_at_utc TEXT,
    backup_status TEXT CHECK (backup_status IN ('queued', 'running', 'failed', 'complete')),
    failure_stage TEXT,
    error TEXT,
    PRIMARY KEY (edition_date, version)
);

CREATE TABLE IF NOT EXISTS verified_drafts (
    edition_date TEXT NOT NULL REFERENCES production_tasks(edition_date),
    version INTEGER NOT NULL CHECK (version > 0),
    collect_attempt_id INTEGER NOT NULL REFERENCES production_attempts(id),
    analyze_attempt_id INTEGER NOT NULL REFERENCES production_attempts(id),
    validate_attempt_id INTEGER NOT NULL REFERENCES production_attempts(id),
    PRIMARY KEY (edition_date, version)
);

-- Legacy price tables and columns are retained for existing databases and backups.
CREATE TABLE IF NOT EXISTS deepseek_price_versions (
    id INTEGER PRIMARY KEY,
    model TEXT NOT NULL,
    currency TEXT NOT NULL CHECK (currency IN ('CNY', 'USD')),
    valid_from TEXT NOT NULL,
    valid_until TEXT,
    enabled_at TEXT NOT NULL,
    checked_on TEXT NOT NULL,
    source_url TEXT NOT NULL,
    off_peak TEXT NOT NULL,
    peak TEXT NOT NULL,
    UNIQUE (model, enabled_at)
);

CREATE TABLE IF NOT EXISTS deepseek_pricing_calendar (
    day TEXT PRIMARY KEY NOT NULL,
    is_holiday INTEGER NOT NULL CHECK (is_holiday IN (0, 1)),
    source_url TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS deepseek_requests (
    id TEXT PRIMARY KEY NOT NULL,
    edition_date TEXT NOT NULL REFERENCES production_tasks(edition_date),
    initiated_by TEXT NOT NULL CHECK (initiated_by IN ('manual', 'automatic')),
    attempt_id INTEGER REFERENCES production_attempts(id),
    model TEXT,
    started_at_utc TEXT NOT NULL,
    finished_at_utc TEXT,
    status TEXT NOT NULL CHECK (status IN ('pending', 'response', 'http_error', 'timeout', 'network_error', 'invalid_response')),
    http_status INTEGER,
    response_model TEXT,
    response_id TEXT,
    usage_json TEXT,
    price_version_id INTEGER REFERENCES deepseek_price_versions(id),
    price_period TEXT CHECK (price_period IN ('off_peak', 'peak', 'holiday_unknown')),
    cost_min TEXT,
    cost_max TEXT
);
CREATE INDEX IF NOT EXISTS deepseek_requests_by_edition ON deepseek_requests(edition_date, started_at_utc);

CREATE TABLE IF NOT EXISTS publication_schedule (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    enabled INTEGER NOT NULL CHECK (enabled IN (0, 1)),
    local_time TEXT NOT NULL,
    effective_at_utc TEXT,
    revision INTEGER NOT NULL,
    CHECK (enabled = 0 OR effective_at_utc IS NOT NULL)
);
INSERT OR IGNORE INTO publication_schedule VALUES (1, 0, '08:15', NULL, 0);

CREATE TABLE IF NOT EXISTS scheduled_publications (
    scheduled_at_utc TEXT PRIMARY KEY NOT NULL,
    edition_date TEXT NOT NULL,
    schedule_revision INTEGER NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('waiting', 'claimed', 'skipped', 'expired')),
    claimed_at_utc TEXT,
    reason TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS scheduled_publications_first_claim
    ON scheduled_publications(edition_date) WHERE claimed_at_utc IS NOT NULL;

CREATE TABLE IF NOT EXISTS scheduled_publication_attempts (
    scheduled_at_utc TEXT NOT NULL REFERENCES scheduled_publications(scheduled_at_utc),
    version INTEGER NOT NULL CHECK (version > 0),
    kind TEXT NOT NULL CHECK (kind IN ('production', 'backup')),
    status TEXT NOT NULL CHECK (status IN ('queued', 'running', 'published', 'skipped', 'failed', 'interrupted')),
    started_at_utc TEXT,
    finished_at_utc TEXT,
    published_at_utc TEXT,
    backup_status TEXT CHECK (backup_status IN ('complete', 'failed')),
    failure_stage TEXT,
    reason TEXT,
    restore_hold INTEGER NOT NULL DEFAULT 0 CHECK (restore_hold IN (0, 1)),
    publication_token TEXT,
    retry_of_version INTEGER CHECK (retry_of_version >= 0),
    PRIMARY KEY (scheduled_at_utc, version)
);

CREATE TABLE IF NOT EXISTS scheduled_restore_actions (
    action_id TEXT PRIMARY KEY NOT NULL,
    scheduled_at_utc TEXT NOT NULL REFERENCES scheduled_publications(scheduled_at_utc),
    version INTEGER NOT NULL CHECK (version >= 0),
    accepted_version INTEGER,
    superseded INTEGER NOT NULL DEFAULT 0 CHECK (superseded IN (0, 1)),
    FOREIGN KEY (scheduled_at_utc, accepted_version)
        REFERENCES scheduled_publication_attempts(scheduled_at_utc, version)
);
CREATE UNIQUE INDEX IF NOT EXISTS scheduled_restore_pending
    ON scheduled_restore_actions(scheduled_at_utc) WHERE accepted_version IS NULL AND superseded = 0;

CREATE TABLE IF NOT EXISTS issue_deletions (
    sequence INTEGER PRIMARY KEY,
    id TEXT UNIQUE NOT NULL,
    edition_date TEXT NOT NULL,
    generation TEXT NOT NULL,
    confirmation TEXT NOT NULL,
    created_at_utc TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('pending', 'complete')),
    artifacts_json TEXT NOT NULL,
    retained_legacy INTEGER NOT NULL DEFAULT 0 CHECK (retained_legacy IN (0, 1)),
    error TEXT,
    retry_at INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS issue_deletions_by_edition ON issue_deletions(edition_date);
CREATE UNIQUE INDEX IF NOT EXISTS issue_deletions_pending
    ON issue_deletions(edition_date) WHERE status = 'pending';
CREATE TABLE IF NOT EXISTS published_issue_deletions (
    id TEXT PRIMARY KEY REFERENCES issue_deletions(id),
    published_at_utc TEXT NOT NULL,
    scheduled_token TEXT,
    old_sha256 TEXT NOT NULL,
    new_sha256 TEXT,
    output_path TEXT NOT NULL,
    committed INTEGER NOT NULL DEFAULT 0 CHECK (committed IN (0, 1)),
    staging_cleaned INTEGER NOT NULL DEFAULT 0 CHECK (staging_cleaned IN (0, 1)),
    error TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS published_issue_deletion_in_progress
    ON published_issue_deletions(committed) WHERE committed = 0;
"""


def initialize(db: sqlite3.Connection) -> None:
    db.row_factory = sqlite3.Row
    db.executescript(SCHEMA)
    with db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("CREATE TABLE IF NOT EXISTS model_settings ("
                   "id INTEGER PRIMARY KEY CHECK (id = 1), model TEXT NOT NULL)")
        initialize_settings(db)
        queue_upgrade = False
        for table, additions in (
            ("items", ITEM_DISPLAY_COLUMNS), ("production_tasks", TASK_ACTION_COLUMNS),
            ("runs", {"outcome": "TEXT CHECK (outcome IN ('skipped_manual'))"}),
            ("publication_approvals", {"restore_hold": TASK_ACTION_COLUMNS["restore_hold"]}),
            ("production_attempts", {"publication_token": "TEXT"}),
            ("issue_deletions", {"retained_legacy": "INTEGER NOT NULL DEFAULT 0 CHECK (retained_legacy IN (0, 1))"}),
            ("published_issue_deletions", {"staging_cleaned": "INTEGER NOT NULL DEFAULT 0 CHECK (staging_cleaned IN (0, 1))"}),
            ("deepseek_requests", {"response_model_reported": "INTEGER NOT NULL DEFAULT 0 CHECK (response_model_reported IN (0, 1))"}),
            ("scheduled_publication_attempts", {"publication_token": "TEXT",
                                               "retry_of_version": "INTEGER CHECK (retry_of_version >= 0)"}),
        ):
            columns = {row["name"] for row in db.execute(f"PRAGMA table_info({table})")}
            for name, definition in additions.items():
                if name not in columns:
                    db.execute(f"ALTER TABLE {table} ADD COLUMN {name} {definition}")
                    queue_upgrade |= name == "restore_hold"
                    if name == "recollect_on_claim":
                        db.execute("""UPDATE production_tasks AS task SET recollect_on_claim = 1
                                      WHERE task.pending_action = 'regenerate' AND task.action_claimed = 0
                                        AND EXISTS (SELECT 1 FROM publication_approvals AS approval
                                            WHERE approval.edition_date = task.edition_date
                                              AND approval.version = task.draft_version AND approval.error = ?)""",
                                   (CONFLICT,))
        if queue_upgrade:
            # Earlier two-file backups contain no way to distinguish copied work from a live queue.
            hold_snapshot_actions(db)
        else:
            register_scheduled_restores(db)
        db.execute("CREATE UNIQUE INDEX IF NOT EXISTS scheduled_publication_token "
                   "ON scheduled_publication_attempts(publication_token) WHERE publication_token IS NOT NULL")


def hold_snapshot_actions(db: sqlite3.Connection) -> None:
    """Keep captured actions and their history available for explicit confirmation."""
    db.execute(f"UPDATE production_tasks SET restore_hold = 1 WHERE {TASK_CAN_RESUME}")
    db.execute(f"UPDATE publication_approvals SET restore_hold = 1 WHERE {APPROVAL_CAN_RESUME}")
    db.execute("""UPDATE production_tasks SET restore_hold = 1
                  WHERE initiated_by = 'automatic' AND status = 'queued' AND automatic_status IS NULL
                    AND edition_date IN (SELECT edition_date FROM scheduled_publications WHERE status = 'claimed')""")
    db.execute("UPDATE publication_schedule SET enabled = 0, revision = revision + 1 WHERE enabled = 1")
    db.execute("UPDATE scheduled_publications SET status = 'expired', reason = 'snapshot_paused' "
               "WHERE status = 'waiting'")
    db.execute("UPDATE scheduled_publication_attempts SET restore_hold = 1 WHERE status IN ('queued', 'running')")
    db.execute("UPDATE scheduled_restore_actions SET superseded = 1 "
               "WHERE accepted_version IS NULL AND superseded = 0")
    register_scheduled_restores(db)


def latest_issue_deletion(db: sqlite3.Connection, day: str):
    return db.execute("SELECT * FROM issue_deletions WHERE edition_date = ? ORDER BY sequence DESC LIMIT 1",
                      (day,)).fetchone()


def pending_public_deletion(db: sqlite3.Connection):
    return db.execute("""SELECT swap.*, removal.edition_date
                         FROM published_issue_deletions AS swap JOIN issue_deletions AS removal USING (id)
                         WHERE swap.committed = 0""").fetchone()


def pending_deletion_cleanups(db, output, *, due=None):
    return db.execute("""SELECT removal.id, removal.edition_date, removal.error,
                                swap.committed = 0 AS public_pending, swap.error AS public_error
                         FROM issue_deletions AS removal
                         LEFT JOIN published_issue_deletions AS swap USING (id)
                         WHERE (removal.status = 'pending' OR
                                (swap.committed = 1 AND swap.staging_cleaned = 0 AND swap.output_path = ?))
                           AND (? IS NULL OR (COALESCE(swap.committed, 1) = 1 AND removal.retry_at <= ?))
                         ORDER BY removal.sequence""", (str(output), due, due))


def recent_github(db, day: str) -> RecentGitHub:
    start = (date.fromisoformat(day) - timedelta(days=3)).isoformat()
    bounds = (start, day)
    eligible = "edition_date >= ? AND edition_date < ? AND published_at_utc IS NOT NULL"
    try:
        editions = tuple(row[0] for row in db.execute(
            f"SELECT edition_date FROM editions WHERE {eligible} ORDER BY edition_date", bounds,
        ))
        rows = db.execute(
            f"""SELECT item.dedupe_key, source.url FROM items AS item
                LEFT JOIN item_sources AS source ON source.item_id = item.id
                WHERE item.section = 'github' AND item.edition_date IN (
                    SELECT edition_date FROM editions WHERE {eligible})""", bounds,
        )
        ids, links = set(), set()
        for key, url in rows:
            identity = repository_id(key)
            if identity is not None:
                ids.add(identity)
            elif url and (link := repository_url(url)):
                links.add(link)
    except sqlite3.Error as error:
        raise GitHubHistoryUnavailable() from error
    return RecentGitHub(editions, frozenset(ids), frozenset(links))


def published_editions(db):
    return dict(db.execute("SELECT edition_date, published_at_utc FROM editions WHERE published_at_utc IS NOT NULL"))


def deleted_publication(db, day, published_at):
    return db.execute("""SELECT swap.* FROM published_issue_deletions AS swap
                         JOIN issue_deletions AS removal USING (id)
                         WHERE swap.committed = 1 AND removal.edition_date = ? AND swap.published_at_utc = ?""",
                      (day, published_at)).fetchone()


def remove_unpublished_issue(db: sqlite3.Connection, day: str) -> None:
    """Remove an already checked issue inside the caller's write transaction."""
    for table in ("deepseek_requests", "publication_approvals", "verified_drafts"):
        db.execute(f"DELETE FROM {table} WHERE edition_date = ?", (day,))
    db.execute("""UPDATE production_tasks SET collect_attempt_id = NULL, analyze_attempt_id = NULL,
                  validate_attempt_id = NULL WHERE edition_date = ?""", (day,))
    for table in ("production_attempts", "production_tasks", "runs"):
        db.execute(f"DELETE FROM {table} WHERE edition_date = ?", (day,))
    db.execute("DELETE FROM item_sources WHERE item_id IN (SELECT id FROM items WHERE edition_date = ?)", (day,))
    for table in ("items", "section_status", "editions"):
        db.execute(f"DELETE FROM {table} WHERE edition_date = ?", (day,))
    db.execute("""UPDATE scheduled_publications SET status = 'skipped', reason = 'edition_deleted'
                  WHERE edition_date = ? AND status = 'waiting'""", (day,))


def register_scheduled_restores(db: sqlite3.Connection) -> None:
    """Issue durable confirmation IDs for scheduled holds, including older restored databases."""
    db.execute(
        """INSERT INTO scheduled_restore_actions (action_id, scheduled_at_utc, version)
           SELECT lower(hex(randomblob(16))), trigger.scheduled_at_utc, COALESCE(attempt.version, 0)
           FROM scheduled_publications AS trigger
           JOIN production_tasks AS task USING (edition_date)
           LEFT JOIN scheduled_publication_attempts AS attempt
             ON attempt.scheduled_at_utc = trigger.scheduled_at_utc
             AND attempt.version = (SELECT MAX(version) FROM scheduled_publication_attempts
                                    WHERE scheduled_at_utc = trigger.scheduled_at_utc)
           WHERE trigger.status = 'claimed' AND (task.restore_hold = 1 OR attempt.restore_hold = 1)
             AND NOT EXISTS (SELECT 1 FROM scheduled_restore_actions AS action
                             WHERE action.scheduled_at_utc = trigger.scheduled_at_utc
                               AND action.accepted_version IS NULL AND action.superseded = 0)"""
    )


def save_edition(
    db: sqlite3.Connection, edition_date: str, window: Window, items: list[Item], *,
    section_status: dict | None = None, replace_prepared: bool = False,
) -> None:
    with db:
        if replace_prepared:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT published_at_utc FROM editions WHERE edition_date = ?",
                             (edition_date,)).fetchone()
            if row is None or row[0] is not None:
                raise ValueError("待替换准备稿已变化或已发布")
            db.execute("DELETE FROM item_sources WHERE item_id IN (SELECT id FROM items WHERE edition_date = ?)",
                       (edition_date,))
            for table in ("items", "section_status", "editions"):
                db.execute(f"DELETE FROM {table} WHERE edition_date = ?", (edition_date,))
        saved = db.execute(
            """INSERT INTO editions (edition_date, window_start_utc, window_end_utc, prepared_at_utc)
               VALUES (?, ?, ?, ?) ON CONFLICT (edition_date) DO NOTHING""",
            (edition_date, utc_text(window.start), utc_text(window.end), utc_text(datetime.now(UTC))),
        )
        if saved.rowcount == 0:
            return

        if section_status is not None:
            db.executemany(
                """INSERT INTO section_status (edition_date, section, status, reason, detail, item_count)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                [(edition_date, section, state["status"], state["reason"], state["detail"], state["item_count"])
                 for section, state in section_status.items()],
            )
        positions = Counter()
        for item in items:
            positions[item.section] += 1
            inserted = db.execute(
                """INSERT INTO items
                       (edition_date, section, position, dedupe_key, title, fact, analysis,
                        unconfirmed, audience, stars_count, github_group, in_latest, limitations, background)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (edition_date, item.section, positions[item.section], item.dedupe_key, item.title,
                 item.fact, item.analysis, item.unconfirmed, item.audience, item.stars_count,
                 item.github_group, item.in_latest, item.limitations, item.background),
            )
            db.executemany(
                """INSERT INTO item_sources (item_id, url, normalized_url, name, source_time_utc)
                   VALUES (?, ?, ?, ?, ?)""",
                [(inserted.lastrowid, source.url, source.normalized_url, source.name, source.source_time_utc)
                 for source in item.sources],
            )


def read_edition(db: sqlite3.Connection, edition_date: str) -> tuple[sqlite3.Row, list[dict]]:
    edition = db.execute("SELECT * FROM editions WHERE edition_date = ?", (edition_date,)).fetchone()
    items = db.execute(
        "SELECT * FROM items WHERE edition_date = ? ORDER BY section, position", (edition_date,)
    )
    sources_by_item = defaultdict(list)
    sources = db.execute(
        """SELECT s.item_id, s.url, s.normalized_url, s.name, s.source_time_utc FROM item_sources AS s
           JOIN items AS i ON i.id = s.item_id
           WHERE i.edition_date = ? ORDER BY s.id""",
        (edition_date,),
    )
    for source in sources:
        sources_by_item[source["item_id"]].append(source)

    return edition, [dict(item, sources=sources_by_item[item["id"]]) for item in items]


def read_section_status(db: sqlite3.Connection, edition_date: str) -> dict:
    rows = db.execute(
        "SELECT section, status, reason, detail, item_count FROM section_status WHERE edition_date = ?",
        (edition_date,),
    )
    return {row["section"]: dict(row) for row in rows}


def matches_prepared_edition(edition: sqlite3.Row, stored: list[dict], states: dict, window: Window,
                             items: list[Item], expected_states: dict) -> bool:
    if (edition["window_start_utc"], edition["window_end_utc"]) != (utc_text(window.start), utc_text(window.end)):
        return False
    actual_states = {name: {key: value for key, value in state.items() if key != "section"}
                     for name, state in states.items()}
    if actual_states != expected_states or len(stored) != len(items):
        return False
    positions = Counter()
    for record, item in zip(stored, sorted(items, key=lambda entry: entry.section), strict=True):
        actual = {key: value for key, value in record.items() if key not in ("id", "edition_date", "position")}
        actual["sources"] = [{key: row[key] for key in row.keys() if key != "item_id"} for row in record["sources"]]
        positions[item.section] += 1
        if record["position"] != positions[item.section] or actual != asdict(item):
            return False
    return True


def read_published_history(db: sqlite3.Connection, edition_date: str) -> list[tuple[sqlite3.Row, list[dict], dict]]:
    dates = db.execute(
        """SELECT edition_date FROM editions
           WHERE published_at_utc IS NOT NULL AND edition_date < ?
           ORDER BY edition_date DESC""",
        (edition_date,),
    )
    history = []
    for row in dates:
        day = row["edition_date"]
        edition, items = read_edition(db, day)
        history.append((edition, items, read_section_status(db, day)))
    return history


def latest_published_date(db: sqlite3.Connection) -> str | None:
    return db.execute("SELECT MAX(edition_date) FROM editions WHERE published_at_utc IS NOT NULL").fetchone()[0]


def mark_published(db: sqlite3.Connection, edition_date: str, published_at: str) -> None:
    with db:
        updated = db.execute(
            """UPDATE editions SET published_at_utc = ?
               WHERE edition_date = ? AND published_at_utc IS NULL""",
            (published_at, edition_date),
        )
        if updated.rowcount != 1:
            raise ValueError("找不到可更新的待发布期次")


def record_run(
    db: sqlite3.Connection,
    edition_date: str,
    started_at: datetime,
    *,
    failure_stage: str | None = None,
    error: str | None = None,
    outcome: str | None = None,
) -> None:
    with db:
        db.execute(
            """INSERT INTO runs
                   (edition_date, started_at_utc, finished_at_utc, status, failure_stage, error, outcome)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (edition_date, utc_text(started_at), utc_text(datetime.now(UTC)),
             "failed" if failure_stage else "success", failure_stage, error, outcome),
        )
