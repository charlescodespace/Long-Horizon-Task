import json
import sqlite3
from contextlib import contextmanager
from pathlib import Path


class RCAStorage:
    """Separate SQLite history for RCA reports and observed recovery outcomes."""

    def __init__(self, path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._connection() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS diagnostics (
                    report_id TEXT PRIMARY KEY,
                    task_id TEXT NOT NULL,
                    step_id TEXT NOT NULL,
                    attempt INTEGER NOT NULL,
                    timestamp TEXT NOT NULL,
                    failure_category TEXT NOT NULL,
                    normalized_error TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'unresolved',
                    report_json TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS diagnostics_pattern
                    ON diagnostics(failure_category, normalized_error);
                CREATE INDEX IF NOT EXISTS diagnostics_step
                    ON diagnostics(task_id, step_id, status);
                CREATE TABLE IF NOT EXISTS recovery_outcomes (
                    outcome_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    report_id TEXT NOT NULL REFERENCES diagnostics(report_id),
                    attempted_at TEXT NOT NULL,
                    resolved INTEGER NOT NULL,
                    selected_strategy_id TEXT,
                    followed INTEGER NOT NULL DEFAULT 0,
                    audit_status TEXT,
                    reason TEXT NOT NULL DEFAULT ''
                );
            """)
            columns = {row["name"] for row in db.execute("PRAGMA table_info(recovery_outcomes)")}
            if "followed" not in columns:
                db.execute(
                    "ALTER TABLE recovery_outcomes ADD COLUMN followed INTEGER NOT NULL DEFAULT 0"
                )

    def _connect(self):
        db = sqlite3.connect(str(self.path), timeout=5)
        db.row_factory = sqlite3.Row
        return db

    @contextmanager
    def _connection(self):
        db = self._connect()
        try:
            yield db
            db.commit()
        finally:
            db.close()

    def prior_pattern(self, category, normalized_error):
        with self._connection() as db:
            rows = db.execute(
                "SELECT report_id, task_id, step_id, failure_category, normalized_error, timestamp "
                "FROM diagnostics WHERE failure_category = ? AND normalized_error = ? "
                "ORDER BY timestamp DESC LIMIT 50",
                (category, normalized_error),
            )
            return [dict(row) for row in rows]

    def previous_for_task(self, task_id):
        with self._connection() as db:
            rows = db.execute(
                "SELECT report_id, step_id, failure_category, normalized_error, timestamp "
                "FROM diagnostics WHERE task_id = ? ORDER BY timestamp, attempt",
                (task_id,),
            )
            return [dict(row) for row in rows]

    def failed_strategies(self, category, normalized_error):
        with self._connection() as db:
            rows = db.execute(
                "SELECT DISTINCT o.selected_strategy_id FROM recovery_outcomes o "
                "JOIN diagnostics d ON d.report_id = o.report_id "
                "WHERE d.failure_category = ? AND d.normalized_error = ? "
                "AND o.resolved = 0 AND o.followed = 1 AND o.selected_strategy_id IS NOT NULL",
                (category, normalized_error),
            )
            return [row["selected_strategy_id"] for row in rows]

    def save_report(self, report, category, normalized_error):
        with self._connection() as db:
            db.execute(
                "INSERT INTO diagnostics(report_id, task_id, step_id, attempt, timestamp, "
                "failure_category, normalized_error, report_json) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (report["report_id"], report["task_id"], report["step_id"], report["attempt"],
                 report["timestamp"], category, normalized_error,
                 json.dumps(report, ensure_ascii=False)),
            )

    def update_report(self, report):
        with self._connection() as db:
            db.execute(
                "UPDATE diagnostics SET report_json = ? WHERE report_id = ?",
                (json.dumps(report, ensure_ascii=False), report["report_id"]),
            )

    def record_outcomes(self, task_id, step_id, resolved, at, audit_status, reason,
                        replans=(), selected_strategy_id=None, strategy_followed=False):
        if strategy_followed and selected_strategy_id is None:
            raise ValueError("A followed recovery strategy must have a selected strategy ID")
        targets = {step_id}
        for replan in reversed(list(replans)):
            if replan.get("alternative") in targets:
                targets.add(replan.get("failed"))
        with self._connection() as db:
            placeholders = ",".join("?" for _ in targets)
            rows = db.execute(
                f"SELECT report_id, report_json FROM diagnostics WHERE task_id = ? "
                f"AND step_id IN ({placeholders}) AND status = 'unresolved' "
                "ORDER BY timestamp DESC",
                (task_id, *targets),
            ).fetchall()
            report_data = [(row, json.loads(row["report_json"])) for row in rows]
            if selected_strategy_id is not None and not any(
                selected_strategy_id in {
                    item.get("strategy_id") for item in report.get("recommendations", [])
                }
                for _, report in report_data
            ):
                raise ValueError(
                    f"Selected recovery strategy is not recommended for task {task_id!r}, step {step_id!r}"
                )
            updated = []
            for row, report in report_data:
                recommendation_ids = {
                    item.get("strategy_id") for item in report.get("recommendations", [])
                }
                row_strategy_id = (
                    selected_strategy_id if selected_strategy_id in recommendation_ids else None
                )
                row_followed = bool(strategy_followed and row_strategy_id is not None)
                db.execute(
                    "INSERT INTO recovery_outcomes(report_id, attempted_at, resolved, "
                    "selected_strategy_id, followed, audit_status, reason) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (row["report_id"], at, int(bool(resolved)), row_strategy_id,
                     int(row_followed), audit_status, reason[:500]),
                )
                counts = db.execute(
                    "SELECT COUNT(*) AS followups, "
                    "SUM(selected_strategy_id IS NOT NULL) AS selections, "
                    "SUM(followed = 1) AS recoveries "
                    "FROM recovery_outcomes WHERE report_id = ?",
                    (row["report_id"],),
                ).fetchone()
                report["recovery_outcome"] = {
                    "resolved": bool(resolved),
                    "follow_up_attempts": counts["followups"],
                    "recovery_attempts": counts["recoveries"] or 0,
                    "selected_strategy_attempts": counts["selections"] or 0,
                    "diagnosis_supported": None,
                    "selected_strategy_id": row_strategy_id,
                    "strategy_followed": row_followed,
                    "last_audit_status": audit_status,
                    "last_reason": reason[:200],
                }
                report["selected_strategy_id"] = row_strategy_id
                report["strategy_followed"] = row_followed
                db.execute(
                    "UPDATE diagnostics SET status = ?, report_json = ? WHERE report_id = ?",
                    ("resolved" if resolved else "unresolved",
                     json.dumps(report, ensure_ascii=False), row["report_id"]),
                )
                updated.append(report)
            return updated

    def summary(self):
        with self._connection() as db:
            total = db.execute("SELECT COUNT(*) FROM diagnostics").fetchone()[0]
            categories = {
                row["failure_category"]: row["count"]
                for row in db.execute(
                    "SELECT failure_category, COUNT(*) AS count FROM diagnostics "
                    "GROUP BY failure_category"
                )
            }
            outcomes = db.execute(
                "SELECT COUNT(*) AS followups, COALESCE(SUM(resolved), 0) AS resolved, "
                "SUM(selected_strategy_id IS NOT NULL) AS selected_attempts, "
                "SUM(followed = 1) AS followed_attempts, "
                "COALESCE(SUM(CASE WHEN followed = 1 THEN resolved ELSE 0 END), 0) "
                "AS followed_resolved "
                "FROM recovery_outcomes"
            ).fetchone()
            followups, resolved = outcomes["followups"], outcomes["resolved"]
            selected_attempts = outcomes["selected_attempts"] or 0
            followed_attempts = outcomes["followed_attempts"] or 0
            return {
                "analysed_failures": total,
                "categories": categories,
                "follow_up_attempts": followups,
                "resolved_follow_ups": resolved,
                "resolution_rate_after_diagnosis": round(resolved / followups, 4) if followups else None,
                "recovery_attempts": followed_attempts,
                "selected_strategy_attempts": selected_attempts,
                "recovery_success_rate": (
                    round(outcomes["followed_resolved"] / followed_attempts, 4)
                    if followed_attempts else None
                ),
                "recovery_success_rate_note": (
                    "No recovery strategies have been explicitly selected."
                    if not selected_attempts else
                    "A recovery strategy was selected, but no follow-through was explicitly confirmed."
                ) if not followed_attempts else None,
                "followed_recovery_attempts": followed_attempts,
            }
