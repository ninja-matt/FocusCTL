"""SQLite WAL journal, circuit breaker state, dead-letter queue, and metadata-only audit log."""

from __future__ import annotations

import json
import os
import sqlite3
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .config import ensure_private_dir

SCHEMA_SQL = """
PRAGMA journal_mode = WAL;
PRAGMA synchronous = NORMAL;
PRAGMA busy_timeout = 5000;

CREATE TABLE IF NOT EXISTS operations (
    operation_id TEXT PRIMARY KEY,
    operation_type TEXT NOT NULL,
    approval_sha256 TEXT,
    target_id TEXT,
    revision_before TEXT,
    status TEXT NOT NULL,          -- pending | succeeded | failed | unknown | reconciled_succeeded | reconciled_not_applied
    result_id TEXT,
    error_code TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    reversibility TEXT,
    summary TEXT
);

CREATE TABLE IF NOT EXISTS dead_letter (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    operation_id TEXT NOT NULL,
    operation_type TEXT NOT NULL,
    target_id TEXT,
    error_code TEXT NOT NULL,
    error_message TEXT NOT NULL,
    created_at TEXT NOT NULL,
    resolved INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS circuit_breaker (
    dependency TEXT PRIMARY KEY,
    state TEXT NOT NULL,           -- closed | open | half_open
    failure_streak INTEGER NOT NULL DEFAULT 0,
    last_failure_ts REAL,
    last_success_ts REAL,
    opened_at_ts REAL,
    open_reason TEXT
);

CREATE TABLE IF NOT EXISTS metrics (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    operation TEXT NOT NULL,
    duration_ms REAL NOT NULL,
    ok INTEGER NOT NULL,
    error_code TEXT
);
"""


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class JournalStore:
    """Thread/process-safe SQLite WAL store with 0600 permissions and BUSY retry."""

    def __init__(self, db_path: Path, audit_log_path: Path) -> None:
        self.db_path = db_path
        self.audit_log_path = audit_log_path
        ensure_private_dir(db_path.parent)
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=5.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout = 5000;")
        return conn

    def _chmod_db_files(self) -> None:
        for suffix in ("", "-wal", "-shm"):
            p = Path(str(self.db_path) + suffix)
            if p.exists():
                try:
                    os.chmod(p, 0o600)
                except OSError:
                    pass

    def _init_db(self) -> None:
        conn = self._connect()
        try:
            conn.executescript(SCHEMA_SQL)
            conn.execute(
                """
                INSERT OR IGNORE INTO circuit_breaker
                    (dependency, state, failure_streak)
                VALUES ('omnifocus', 'closed', 0)
                """
            )
        finally:
            conn.close()
        self._chmod_db_files()

    def _run_tx(self, fn: Any) -> Any:
        """Execute a write transaction with BUSY retry and exponential backoff."""
        delay = 0.05
        for attempt in range(5):
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                result = fn(conn)
                conn.execute("COMMIT")
                self._chmod_db_files()
                return result
            except sqlite3.OperationalError as exc:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                if "locked" in str(exc).lower() or "busy" in str(exc).lower():
                    if attempt < 4:
                        time.sleep(delay)
                        delay *= 2
                        continue
                raise
            except Exception:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise
            finally:
                conn.close()
        raise RuntimeError("Unreachable SQLite transaction retry exhaustion")

    # ---- Operation Idempotency & Journal ----

    def get_operation(self, operation_id: str) -> dict[str, Any] | None:
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT * FROM operations WHERE operation_id = ?", (operation_id,)
            ).fetchone()
            return dict(row) if row else None
        finally:
            conn.close()

    def record_intent(
        self,
        operation_id: str,
        operation_type: str,
        approval_sha256: str | None,
        target_id: str | None,
        revision_before: str | None,
        reversibility: str,
        summary: str,
    ) -> dict[str, Any] | None:
        """Insert pending intent (metadata-only summary). Returns existing row if duplicate."""
        now = _utc_now_iso()

        def _tx(conn: sqlite3.Connection) -> dict[str, Any] | None:
            existing = conn.execute(
                "SELECT * FROM operations WHERE operation_id = ?", (operation_id,)
            ).fetchone()
            if existing:
                return dict(existing)
            conn.execute(
                """
                INSERT INTO operations (
                    operation_id, operation_type, approval_sha256, target_id,
                    revision_before, status, created_at, updated_at, reversibility, summary
                ) VALUES (?, ?, ?, ?, ?, 'pending', ?, ?, ?, ?)
                """,
                (
                    operation_id,
                    operation_type,
                    approval_sha256,
                    target_id,
                    revision_before,
                    now,
                    now,
                    reversibility,
                    summary[:240],
                ),
            )
            return None

        return self._run_tx(_tx)

    def update_operation(
        self,
        operation_id: str,
        status: str,
        result_id: str | None = None,
        error_code: str | None = None,
    ) -> None:
        now = _utc_now_iso()

        def _tx(conn: sqlite3.Connection) -> None:
            conn.execute(
                """
                UPDATE operations
                SET status = ?, result_id = COALESCE(?, result_id),
                    error_code = ?, updated_at = ?
                WHERE operation_id = ?
                """,
                (status, result_id, error_code, now, operation_id),
            )

        self._run_tx(_tx)

    def record_dead_letter(
        self,
        operation_id: str,
        operation_type: str,
        target_id: str | None,
        error_code: str,
        error_message: str,
    ) -> None:
        now = _utc_now_iso()

        def _tx(conn: sqlite3.Connection) -> None:
            conn.execute(
                """
                INSERT INTO dead_letter
                    (operation_id, operation_type, target_id, error_code, error_message, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (operation_id, operation_type, target_id, error_code, error_message[:500], now),
            )

        self._run_tx(_tx)

    def resolve_dead_letter(self, operation_id: str) -> int:
        def _tx(conn: sqlite3.Connection) -> int:
            cur = conn.execute(
                "UPDATE dead_letter SET resolved = 1 WHERE operation_id = ? AND resolved = 0",
                (operation_id,),
            )
            return int(cur.rowcount)

        return int(self._run_tx(_tx))

    def get_dead_letters(self, unresolved_only: bool = True) -> list[dict[str, Any]]:
        conn = self._connect()
        try:
            q = "SELECT * FROM dead_letter" + (" WHERE resolved = 0" if unresolved_only else "") + " ORDER BY id DESC"
            return [dict(r) for r in conn.execute(q).fetchall()]
        finally:
            conn.close()

    # ---- Circuit Breaker (with atomic half_open probe lease) ----

    def get_breaker(self, dependency: str = "omnifocus") -> dict[str, Any]:
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT * FROM circuit_breaker WHERE dependency = ?", (dependency,)
            ).fetchone()
            if not row:
                return {
                    "dependency": dependency,
                    "state": "closed",
                    "failure_streak": 0,
                    "last_failure_ts": None,
                    "last_success_ts": None,
                    "opened_at_ts": None,
                    "open_reason": None,
                }
            return dict(row)
        finally:
            conn.close()

    def try_acquire_half_open(self, cooldown_s: int, dependency: str = "omnifocus") -> tuple[bool, dict[str, Any]]:
        """Atomically transition open -> half_open if cooldown elapsed so only 1 caller probes."""
        now = time.time()

        def _tx(conn: sqlite3.Connection) -> tuple[bool, dict[str, Any]]:
            row = conn.execute(
                "SELECT * FROM circuit_breaker WHERE dependency = ?", (dependency,)
            ).fetchone()
            if not row:
                return True, {"dependency": dependency, "state": "closed", "failure_streak": 0}
            d = dict(row)
            if d["state"] == "closed":
                return True, d
            if d["state"] == "half_open":
                # Another caller is currently probing; block stampede
                return False, d
            opened_at = float(d.get("opened_at_ts") or 0.0)
            if now - opened_at < cooldown_s:
                return False, d
            conn.execute(
                "UPDATE circuit_breaker SET state = 'half_open' WHERE dependency = ?",
                (dependency,),
            )
            d["state"] = "half_open"
            return True, d

        return self._run_tx(_tx)

    @staticmethod
    def _record_success(conn: sqlite3.Connection, dependency: str, now: float) -> None:
        conn.execute(
            """
            INSERT INTO circuit_breaker
                (dependency, state, failure_streak, last_success_ts, opened_at_ts, open_reason)
            VALUES (?, 'closed', 0, ?, NULL, NULL)
            ON CONFLICT(dependency) DO UPDATE SET
                state = 'closed',
                failure_streak = 0,
                last_success_ts = excluded.last_success_ts,
                opened_at_ts = NULL,
                open_reason = NULL
            """,
            (dependency, now),
        )

    def record_success(self, dependency: str = "omnifocus") -> None:
        self._run_tx(lambda conn: self._record_success(conn, dependency, time.time()))

    def record_failure(
        self,
        reason: str,
        threshold: int,
        immediate_trip: bool = False,
        dependency: str = "omnifocus",
    ) -> dict[str, Any]:
        now = time.time()

        def _tx(conn: sqlite3.Connection) -> dict[str, Any]:
            row = conn.execute(
                "SELECT * FROM circuit_breaker WHERE dependency = ?", (dependency,)
            ).fetchone()
            streak = (int(row["failure_streak"]) if row else 0) + 1
            was_half_open = bool(row and row["state"] == "half_open")
            should_open = immediate_trip or was_half_open or streak >= threshold
            new_state = "open" if should_open else "closed"
            opened_at = now if should_open else (row["opened_at_ts"] if row else None)
            open_reason = reason if should_open else (row["open_reason"] if row else None)
            conn.execute(
                """
                INSERT INTO circuit_breaker
                    (dependency, state, failure_streak, last_failure_ts, opened_at_ts, open_reason)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(dependency) DO UPDATE SET
                    state = excluded.state,
                    failure_streak = excluded.failure_streak,
                    last_failure_ts = excluded.last_failure_ts,
                    opened_at_ts = excluded.opened_at_ts,
                    open_reason = excluded.open_reason
                """,
                (dependency, new_state, streak, now, opened_at, open_reason),
            )
            return {
                "dependency": dependency,
                "state": new_state,
                "failure_streak": streak,
                "opened_at_ts": opened_at,
                "open_reason": open_reason,
            }

        return self._run_tx(_tx)

    def reset_breaker(self, dependency: str = "omnifocus") -> dict[str, Any]:
        def _tx(conn: sqlite3.Connection) -> None:
            conn.execute(
                """
                UPDATE circuit_breaker
                SET state = 'closed', failure_streak = 0, opened_at_ts = NULL, open_reason = NULL
                WHERE dependency = ?
                """,
                (dependency,),
            )

        self._run_tx(_tx)
        return self.get_breaker(dependency)

    # ---- Metrics & Audit Log (Metadata-Only, Zero Sensitive Content) ----

    def record_metric(
        self, operation: str, duration_ms: float, ok: bool, error_code: str | None = None
    ) -> None:
        now = time.time()

        def _tx(conn: sqlite3.Connection) -> None:
            inserted = conn.execute(
                "INSERT INTO metrics (ts, operation, duration_ms, ok, error_code) VALUES (?, ?, ?, ?, ?)",
                (now, operation, round(duration_ms, 2), 1 if ok else 0, error_code),
            )
            conn.execute("DELETE FROM metrics WHERE id <= ?", (inserted.lastrowid - 2000,))
            if ok:
                self._record_success(conn, "omnifocus", now)

        self._run_tx(_tx)

    def get_metrics_summary(self) -> dict[str, Any]:
        conn = self._connect()
        try:
            rows = conn.execute(
                "SELECT duration_ms, ok FROM metrics ORDER BY id DESC LIMIT 100"
            ).fetchall()
            if not rows:
                return {"sample_size": 0, "p95_latency_ms": None, "success_rate": None}
            durations = sorted(float(r["duration_ms"]) for r in rows)
            ok_count = sum(int(r["ok"]) for r in rows)
            p95_idx = min(len(durations) - 1, int(len(durations) * 0.95))
            return {
                "sample_size": len(rows),
                "p95_latency_ms": round(durations[p95_idx], 2),
                "success_rate": round(ok_count / len(rows), 4),
            }
        finally:
            conn.close()

    def write_audit(
        self,
        action: str,
        status: str,
        operation_id: str | None = None,
        target_id: str | None = None,
        error_code: str | None = None,
        reversibility: str | None = None,
    ) -> None:
        """Append metadata-only audit entry (never task names, notes, or secrets)."""
        entry = {
            "ts": _utc_now_iso(),
            "action": action,
            "status": status,
            "operation_id": operation_id,
            "target_id": target_id,
            "error_code": error_code,
            "reversibility": reversibility,
        }
        line = json.dumps(entry, separators=(",", ":")) + "\n"
        fd = os.open(str(self.audit_log_path), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        try:
            os.write(fd, line.encode("utf-8"))
        finally:
            os.close(fd)
