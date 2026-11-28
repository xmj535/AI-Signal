import sqlite3

from .storage import APPROVAL_CAN_RESUME
from .task_records import timestamp


PENDING_APPROVAL = f"""
    SELECT * FROM publication_approvals
    WHERE restore_hold = 0 AND ({APPROVAL_CAN_RESUME})
    ORDER BY (started_at_utc IS NOT NULL) DESC, approved_at_utc, edition_date LIMIT 1
"""


def approval_pending(row: sqlite3.Row | None) -> bool:
    return row is not None and not row["restore_hold"] and (row["status"] in ("queued", "running")
                                or row["backup_status"] in ("queued", "running"))


def record_snapshot_receipt(db: sqlite3.Connection, day: str, published_at: str, backup_status: str) -> None:
    """Reconcile an approval when another publication run handled its snapshot."""
    approvals = ApprovalRecords(db, day)
    receipt = approvals.latest()
    if (receipt is None or receipt["status"] not in ("running", "published")
            or receipt["published_at_utc"] not in (None, published_at)):
        return
    with db:
        approvals.mark_published(receipt["version"], published_at, backup_status,
                                 failure_stage="backup" if backup_status == "failed" else None,
                                 error="backup_failed" if backup_status == "failed" else None)


class ApprovalRecords:
    def __init__(self, db: sqlite3.Connection, day: str):
        self.db = db
        self.day = day

    def latest(self) -> sqlite3.Row | None:
        return self.db.execute(
            "SELECT * FROM publication_approvals WHERE edition_date = ? ORDER BY version DESC LIMIT 1",
            (self.day,),
        ).fetchone()

    def approve(self, version: int, digests: tuple[str, str, str]) -> None:
        self.db.execute(
            """INSERT INTO publication_approvals
                   (edition_date, version, candidates_sha256, analysis_sha256, validation_sha256,
                    approved_at_utc, status)
               VALUES (?, ?, ?, ?, ?, ?, 'queued')
               ON CONFLICT (edition_date, version) DO UPDATE SET
                   candidates_sha256 = excluded.candidates_sha256, analysis_sha256 = excluded.analysis_sha256,
                   validation_sha256 = excluded.validation_sha256, approved_at_utc = excluded.approved_at_utc,
                   status = 'queued', started_at_utc = NULL, finished_at_utc = NULL,
                   failure_stage = NULL, error = NULL""",
            (self.day, version, *digests, timestamp()),
        )

    def update(self, version: int, **fields) -> None:
        assignments = ", ".join(f"{field} = ?" for field in fields)
        self.db.execute(
            f"UPDATE publication_approvals SET {assignments} WHERE edition_date = ? AND version = ?",
            (*fields.values(), self.day, version),
        )

    def mark_published(self, version: int, published_at: str, backup_status: str, *,
                       failure_stage: str | None = None, error: str | None = None) -> None:
        finished = timestamp() if backup_status in ("complete", "failed") else None
        self.update(version, status="published", published_at_utc=published_at, backup_status=backup_status,
                    finished_at_utc=finished, failure_stage=failure_stage, error=error, restore_hold=0)
