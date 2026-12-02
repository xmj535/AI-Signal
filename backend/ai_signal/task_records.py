import json
import sqlite3
from datetime import UTC, datetime

from .brief import utc_text
from .model_selection import InvalidModelConfiguration, default_model


STAGES = ("collect", "analyze", "validate")


def timestamp() -> str:
    return utc_text(datetime.now(UTC))


class TaskRecords:
    def __init__(self, db: sqlite3.Connection, edition_date: str, *, clock=timestamp):
        self.db = db
        self.edition_date = edition_date
        self.clock = clock

    def create(self, initiated_by: str) -> None:
        now = timestamp()
        self.db.execute(
            """INSERT INTO production_tasks (edition_date, initiated_by, status, created_at_utc, updated_at_utc)
               VALUES (?, ?, 'queued', ?, ?) ON CONFLICT (edition_date) DO NOTHING""",
            (self.edition_date, initiated_by, now, now),
        )

    def claim_automatic(self, *, needs_analysis: bool) -> bool:
        model_error = None
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            task = self.task()
            if task is not None and task["initiated_by"] == "manual":
                return False
            self.create("automatic")
            self.release_snapshot_hold()
            self.interrupt_automatic_stages()
            try:
                if needs_analysis:
                    self.model_for_request(refresh=task is not None and task["automatic_status"] == "failed")
            except InvalidModelConfiguration as error:
                model_error = error
                self.update_automatic("failed", stage="check", error=error.code)
            else:
                self.update_automatic("running", stage="check")
        if model_error is not None:
            raise model_error
        return True

    def release_snapshot_hold(self) -> None:
        self.db.execute("UPDATE production_tasks SET restore_hold = 0 WHERE edition_date = ?", (self.edition_date,))

    def update_automatic(self, status: str, *, stage: str | None = None, backup: str | None = None,
                         error: str | None = None) -> None:
        if stage == "check":
            self.clear_automatic_validation()
        self.db.execute(
            """UPDATE production_tasks SET automatic_status = ?, automatic_stage = ?, automatic_backup = ?,
                   error = ?, updated_at_utc = ? WHERE edition_date = ?""",
            (status, stage, backup, error, self.clock(), self.edition_date),
        )

    def clear_automatic_validation(self) -> None:
        self.db.execute(
            """UPDATE production_tasks SET validate_attempt_id = NULL
               WHERE edition_date = ? AND initiated_by = 'automatic'""", (self.edition_date,),
        )

    def interrupt_automatic_stages(self, publication_token: str | None = None) -> None:
        self.db.execute(
            """UPDATE production_attempts SET status = 'interrupted', finished_at_utc = ?, error = 'incomplete_attempt'
               WHERE edition_date = ? AND status = 'running' AND (? IS NULL OR publication_token = ?)""",
            (self.clock(), self.edition_date, publication_token, publication_token),
        )

    def queue_action(self, action: str, model: str | None, *, explicit: bool, recollect: bool) -> None:
        self.db.execute(
            """UPDATE production_tasks SET pending_action = ?, action_claimed = 0, updated_at_utc = ?,
                   requested_model = ?, explicit_model = ?, recollect_on_claim = ?
               WHERE edition_date = ?""",
            (action, timestamp(), model, explicit, recollect, self.edition_date),
        )

    def active_analysis_summary(self, task) -> dict:
        row = self.db.execute("SELECT summary_json FROM production_attempts WHERE id = ? AND edition_date = ?",
                              (task["analyze_attempt_id"], self.edition_date)).fetchone()
        return json.loads(row[0]) if row and row[0] else {}

    def model_for_request(self, *, refresh: bool = False) -> str:
        model = None if refresh else self.task()["requested_model"]
        if model is None:
            model = default_model(self.db)[0]
            self.db.execute("UPDATE production_tasks SET requested_model = ? WHERE edition_date = ?",
                            (model, self.edition_date))
        return model

    def discard_analysis(self, *, recollect: bool = False) -> None:
        with self.db:
            self.db.execute(
                """UPDATE production_tasks SET analyze_attempt_id = NULL, validate_attempt_id = NULL,
                       collect_attempt_id = CASE WHEN ? THEN NULL ELSE collect_attempt_id END
                   WHERE edition_date = ?""", (recollect, self.edition_date),
            )

    def claim_action(self, action: str) -> None:
        with self.db:
            self.db.execute(
                """UPDATE production_tasks SET action_claimed = 1, status = 'queued', current_stage = NULL,
                       error = NULL, finished_at_utc = NULL, updated_at_utc = ?,
                       collect_attempt_id = CASE WHEN recollect_on_claim THEN NULL ELSE collect_attempt_id END,
                       analyze_attempt_id = CASE WHEN ? = 'regenerate' THEN NULL ELSE analyze_attempt_id END,
                       validate_attempt_id = CASE WHEN ? = 'regenerate' THEN NULL ELSE validate_attempt_id END
                   WHERE edition_date = ?""",
                (timestamp(), action, action, self.edition_date),
            )

    def finish_action(self) -> None:
        with self.db:
            self.db.execute(
                """UPDATE production_tasks SET pending_action = NULL, action_claimed = 0, recollect_on_claim = 0
                   WHERE edition_date = ?""",
                (self.edition_date,),
            )

    def task(self) -> sqlite3.Row | None:
        return self.db.execute(
            "SELECT * FROM production_tasks WHERE edition_date = ?", (self.edition_date,),
        ).fetchone()

    def attempts(self) -> list[sqlite3.Row]:
        return self.db.execute(
            """SELECT stage.*, scheduled.version AS scheduled_version FROM production_attempts AS stage
               LEFT JOIN scheduled_publication_attempts AS scheduled ON scheduled.publication_token = stage.publication_token
               WHERE stage.edition_date = ? ORDER BY stage.id""", (self.edition_date,),
        ).fetchall()

    def verified_version(self, version: int):
        return self.db.execute(
            "SELECT * FROM verified_drafts WHERE edition_date = ? AND version = ?", (self.edition_date, version),
        ).fetchone()

    def start(self, stage: str, input_sha: str | None, *, reused_path: str | None = None,
              automatic: bool = False, publication_token: str | None = None) -> sqlite3.Row:
        now = self.clock()
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            number = self.db.execute(
                """SELECT COALESCE(MAX(attempt_number), 0) + 1 FROM production_attempts
                   WHERE edition_date = ? AND stage = ?""",
                (self.edition_date, stage),
            ).fetchone()[0]
            path = reused_path or f"{self.edition_date}/{stage}/{number}.json"
            attempt = self.db.execute(
                """INSERT INTO production_attempts
                       (edition_date, stage, attempt_number, status, started_at_utc, artifact_path, input_sha256,
                        publication_token)
                   VALUES (?, ?, ?, 'running', ?, ?, ?, ?) RETURNING *""",
                (self.edition_date, stage, number, now, path, input_sha, publication_token),
            ).fetchone()
            if automatic:
                self.update_automatic("running", stage=stage)
            else:
                self.db.execute(
                    """UPDATE production_tasks SET status = 'running', current_stage = ?,
                           updated_at_utc = ?, finished_at_utc = NULL, error = NULL WHERE edition_date = ?""",
                    (stage, now, self.edition_date),
                )
        return attempt

    def succeed(self, attempt: sqlite3.Row, sha: str | None, summary: dict, *, reused: bool = False,
                automatic: bool = False) -> sqlite3.Row:
        now = self.clock()
        stage = attempt["stage"]
        ready = stage == "validate"
        with self.db:
            result = self.db.execute(
                """UPDATE production_attempts SET status = ?, finished_at_utc = ?, sha256 = ?, summary_json = ?
                   WHERE id = ? RETURNING *""",
                ("reused" if reused else "success", now, sha, json.dumps(summary, ensure_ascii=False), attempt["id"]),
            ).fetchone()
            if automatic:
                self.db.execute(
                    f"UPDATE production_tasks SET {stage}_attempt_id = ? WHERE edition_date = ?",
                    (attempt["id"], self.edition_date),
                )
                return result
            self.db.execute(
                f"""UPDATE production_tasks SET {stage}_attempt_id = ?, status = ?, current_stage = ?,
                       updated_at_utc = ?, finished_at_utc = ?, draft_version = draft_version + ?
                   WHERE edition_date = ?""",
                (attempt["id"], "ready_for_review" if ready else "running", None if ready else stage,
                 now, now if ready else None, int(ready and not reused), self.edition_date),
            )
            if ready and not reused:
                self.db.execute(
                    """INSERT INTO verified_drafts
                       (edition_date, version, collect_attempt_id, analyze_attempt_id, validate_attempt_id)
                       SELECT edition_date, draft_version, collect_attempt_id, analyze_attempt_id, validate_attempt_id
                       FROM production_tasks WHERE edition_date = ?""", (self.edition_date,),
                )
        return result

    def stop(self, stage: str, status: str, error: str, *, summary: dict | None = None,
             rejected_artifact: sqlite3.Row | None = None) -> None:
        now = timestamp()
        clear = ", ".join(f"{name}_attempt_id = NULL" for name in STAGES[STAGES.index(stage):])
        encoded = json.dumps(summary, ensure_ascii=False) if summary is not None else None
        with self.db:
            if rejected_artifact is not None:
                self.db.execute(
                    """INSERT INTO production_attempts
                           (edition_date, stage, attempt_number, status, started_at_utc, finished_at_utc,
                            artifact_path, input_sha256, summary_json, error)
                       SELECT ?, ?, COALESCE(MAX(attempt_number), 0) + 1, 'failed', ?, ?, ?, ?, ?, ?
                       FROM production_attempts WHERE edition_date = ? AND stage = ?""",
                    (self.edition_date, stage, now, now, rejected_artifact["artifact_path"],
                     rejected_artifact["input_sha256"], encoded, error, self.edition_date, stage),
                )
            self.db.execute(
                """UPDATE production_attempts SET status = CASE WHEN stage = ? THEN ? ELSE 'interrupted' END,
                       finished_at_utc = ?, error = ?,
                       summary_json = CASE WHEN stage = ? THEN COALESCE(?, summary_json) ELSE summary_json END
                   WHERE edition_date = ? AND status = 'running'""",
                (stage, status, now, error, stage, encoded, self.edition_date),
            )
            self.db.execute(
                f"""UPDATE production_tasks SET {clear}, status = ?, current_stage = ?, error = ?,
                       updated_at_utc = ?, finished_at_utc = ? WHERE edition_date = ?""",
                (status, stage, error, now, now, self.edition_date),
            )

    def fail_automatic_stage(self, attempt, code, summary):
        with self.db:
            self.db.execute(
                """UPDATE production_attempts SET status = 'failed', finished_at_utc = ?, error = ?,
                       summary_json = ? WHERE id = ?""",
                (self.clock(), code, json.dumps(summary, ensure_ascii=False), attempt["id"]),
            )
            self.update_automatic("failed", stage=attempt["stage"], error=code)

    def note_stage_summary(self, attempt_id: int, summary: dict) -> None:
        with self.db:
            self.db.execute(
                """UPDATE production_attempts SET summary_json = ?
                   WHERE id = ? AND edition_date = ? AND status = 'running'""",
                (json.dumps(summary, ensure_ascii=False), attempt_id, self.edition_date),
            )

    def note_analysis_response(self, attempt_id: int, summary: dict) -> None:
        self.note_stage_summary(attempt_id, summary)
    def snapshot(self, artifact_root: str) -> dict | None:
        task = self.task()
        if task is None:
            return None
        attempts = {}
        for row in self.attempts():
            attempt = dict(row)
            raw = attempt.pop("summary_json")
            attempt["summary"] = json.loads(raw) if raw is not None else None
            attempts[row["id"]] = attempt
        return {
            **dict(task),
            "artifact_root": artifact_root,
            "attempts": list(attempts.values()),
            "active_artifacts": {stage: attempts[task[f"{stage}_attempt_id"]] for stage in STAGES
                                 if task[f"{stage}_attempt_id"] in attempts},
        }
