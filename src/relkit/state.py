"""SQLite state file: run history, alert dedup state, and bookkeeping timestamps.

Each operation opens and closes its own connection, so a state file is never held open
between calls (important on Windows) and a crash mid-job leaves nothing locked.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from relkit.clock import ensure_utc

RUNNING = "running"
OK = "ok"
FAILED = "failed"
TIMED_OUT = "timed_out"
SUSPECT = "ok_but_suspect"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job TEXT NOT NULL,
    started_at TEXT NOT NULL,
    ended_at TEXT,
    status TEXT NOT NULL,
    duration_s REAL,
    row_count INTEGER,
    summary TEXT
);
CREATE INDEX IF NOT EXISTS runs_job_started ON runs (job, started_at);
CREATE TABLE IF NOT EXISTS alert_state (
    key TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    severity TEXT NOT NULL,
    message TEXT NOT NULL,
    first_seen TEXT NOT NULL,
    last_seen TEXT NOT NULL,
    repeats INTEGER NOT NULL DEFAULT 0,
    escalated INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""


class StateError(RuntimeError):
    """The state file is missing, unreadable, or not a relkit state file."""


@dataclass(frozen=True)
class Run:
    id: int
    job: str
    started_at: datetime
    ended_at: datetime | None
    status: str
    duration_s: float | None
    row_count: int | None
    summary: str | None


@dataclass(frozen=True)
class AlertState:
    key: str
    kind: str
    severity: str
    message: str
    first_seen: datetime
    last_seen: datetime
    repeats: int
    escalated: bool


def _ts(value: datetime) -> str:
    return ensure_utc(value).isoformat()


def _parse(value: str | None) -> datetime | None:
    return None if value is None else datetime.fromisoformat(value)


class StateStore:
    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)

    # -- connection handling -------------------------------------------------

    @contextmanager
    def _connect(self, create: bool) -> Iterator[sqlite3.Connection]:
        if not create and not self.path.is_file():
            raise StateError(f"state file not found: {self.path}")
        try:
            if create:
                self.path.parent.mkdir(parents=True, exist_ok=True)
            with closing(sqlite3.connect(self.path, timeout=10)) as conn:
                conn.row_factory = sqlite3.Row
                with conn:
                    if create:
                        conn.executescript(_SCHEMA)
                    yield conn
        except sqlite3.Error as exc:
            raise StateError(f"state file {self.path} is unreadable: {exc}") from exc
        except OSError as exc:
            raise StateError(f"cannot open state file {self.path}: {exc}") from exc

    def initialize(self, now: datetime) -> None:
        """Create the file and tables if needed and remember when monitoring began."""
        with self._connect(create=True) as conn:
            conn.execute(
                "INSERT OR IGNORE INTO meta (key, value) VALUES ('created_at', ?)", (_ts(now),)
            )

    def check_readable(self) -> None:
        """Raise StateError unless the file exists and looks like a relkit state file."""
        with self._connect(create=False) as conn:
            tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master")}
        missing = {"runs", "alert_state", "meta"} - tables
        if missing:
            raise StateError(
                f"state file {self.path} is not a relkit state file "
                f"(missing tables: {', '.join(sorted(missing))})"
            )

    # -- runs (written by the heartbeat) -------------------------------------

    def start_run(self, job: str, now: datetime) -> int:
        self.initialize(now)
        with self._connect(create=False) as conn:
            cur = conn.execute(
                "INSERT INTO runs (job, started_at, status) VALUES (?, ?, ?)",
                (job, _ts(now), RUNNING),
            )
            self._touch(conn, "last_job_write_at", now)
            assert cur.lastrowid is not None
            return cur.lastrowid

    def finish_run(
        self,
        run_id: int,
        now: datetime,
        status: str,
        row_count: int | None,
        summary: str | None,
    ) -> None:
        with self._connect(create=False) as conn:
            row = conn.execute("SELECT started_at FROM runs WHERE id = ?", (run_id,)).fetchone()
            if row is None:
                raise StateError(f"run {run_id} not found in {self.path}")
            started = datetime.fromisoformat(row["started_at"])
            conn.execute(
                "UPDATE runs SET ended_at = ?, status = ?, duration_s = ?, row_count = ?, "
                "summary = ? WHERE id = ?",
                (
                    _ts(now),
                    status,
                    (ensure_utc(now) - started).total_seconds(),
                    row_count,
                    summary,
                    run_id,
                ),
            )
            self._touch(conn, "last_job_write_at", now)

    def mark_timed_out(self, run_id: int, now: datetime, summary: str) -> None:
        """Used by the watchdog for a run that never reported back."""
        with self._connect(create=False) as conn:
            conn.execute(
                "UPDATE runs SET status = ?, summary = ? WHERE id = ? AND status = ?",
                (TIMED_OUT, summary, run_id, RUNNING),
            )

    def recent_runs(self, job: str, limit: int = 20) -> list[Run]:
        """Most recent first."""
        with self._connect(create=False) as conn:
            rows = conn.execute(
                "SELECT * FROM runs WHERE job = ? ORDER BY started_at DESC, id DESC LIMIT ?",
                (job, limit),
            ).fetchall()
        return [
            Run(
                id=r["id"],
                job=r["job"],
                started_at=datetime.fromisoformat(r["started_at"]),
                ended_at=_parse(r["ended_at"]),
                status=r["status"],
                duration_s=r["duration_s"],
                row_count=r["row_count"],
                summary=r["summary"],
            )
            for r in rows
        ]

    # -- alert dedup state (written by the watchdog) -------------------------

    def alert_states(self) -> dict[str, AlertState]:
        with self._connect(create=False) as conn:
            rows = conn.execute("SELECT * FROM alert_state").fetchall()
        return {
            r["key"]: AlertState(
                key=r["key"],
                kind=r["kind"],
                severity=r["severity"],
                message=r["message"],
                first_seen=datetime.fromisoformat(r["first_seen"]),
                last_seen=datetime.fromisoformat(r["last_seen"]),
                repeats=r["repeats"],
                escalated=bool(r["escalated"]),
            )
            for r in rows
        }

    def save_alert_state(self, state: AlertState) -> None:
        with self._connect(create=False) as conn:
            conn.execute(
                "INSERT OR REPLACE INTO alert_state "
                "(key, kind, severity, message, first_seen, last_seen, repeats, escalated) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    state.key,
                    state.kind,
                    state.severity,
                    state.message,
                    _ts(state.first_seen),
                    _ts(state.last_seen),
                    state.repeats,
                    int(state.escalated),
                ),
            )

    def delete_alert_state(self, key: str) -> None:
        with self._connect(create=False) as conn:
            conn.execute("DELETE FROM alert_state WHERE key = ?", (key,))

    # -- bookkeeping timestamps ----------------------------------------------

    def get_time(self, key: str) -> datetime | None:
        with self._connect(create=False) as conn:
            row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return None if row is None else datetime.fromisoformat(row["value"])

    def set_time(self, key: str, when: datetime) -> None:
        with self._connect(create=False) as conn:
            self._touch(conn, key, when)

    @staticmethod
    def _touch(conn: sqlite3.Connection, key: str, when: datetime) -> None:
        conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)", (key, _ts(when)))
