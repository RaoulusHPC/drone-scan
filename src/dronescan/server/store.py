# SPDX-License-Identifier: AGPL-3.0-or-later
"""Persistent job store in SQLite (``<workspace>/jobs.sqlite3``, KAN-52).

Two tables: ``jobs`` (one row per job, current state) and ``job_events`` (append-only
progress log, the source of the SSE stream; ``seq`` is the SSE event id). A status change
and its event are written in one transaction, so a reader that sees a final status also
sees the final event. Every operation opens its own connection (thread-safe, WAL mode).
"""

from __future__ import annotations

import json
import sqlite3
import time
import uuid
from collections.abc import Iterator
from contextlib import closing, contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

import structlog
from pydantic import BaseModel, Field

DB_NAME = "jobs.sqlite3"
_BUSY_TIMEOUT_S = 30.0
_CHECKPOINT_TRIES = 5
_CHECKPOINT_WAIT_S = 0.05

log = structlog.get_logger(__name__)

JobStatus = Literal["queued", "running", "succeeded", "failed", "cancelled", "interrupted"]
FINAL: frozenset[JobStatus] = frozenset({"succeeded", "failed", "cancelled", "interrupted"})
RESUMABLE: frozenset[JobStatus] = frozenset({"failed", "cancelled", "interrupted"})
EventType = Literal["job", "stage"]
StageStatus = Literal[
    "running", "ok", "skipped", "input_missing", "quality_insufficient", "oom", "error"
]

_SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    id TEXT PRIMARY KEY,
    scan_id TEXT NOT NULL,
    created TEXT NOT NULL,
    data TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS jobs_scan ON jobs (scan_id);
CREATE TABLE IF NOT EXISTS job_events (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id TEXT NOT NULL REFERENCES jobs (id),
    data TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS job_events_job ON job_events (job_id, seq);
"""


def _now() -> datetime:
    return datetime.now(UTC)


class Job(BaseModel):
    """A pipeline job: stages of one scan, run one after another."""

    id: str
    scan_id: str
    stages: list[str]
    profile: str | None = Field(description="Profile of the stages; None: the server's profile.")
    preview: bool = Field(default=False, description="Started as a quick preview (KAN-100).")
    force: bool
    accept_quality: bool = Field(
        default=False,
        description="Process a red quality ampel anyway (`ingest --accept-quality`, KAN-99).",
    )
    status: JobStatus = "queued"
    stages_done: int = Field(default=0, description="Finished stages; resume starts after them.")
    current_stage: str | None = None
    progress: float = Field(default=0.0, ge=0, le=100, description="Percent of the stages done.")
    oom_retried: bool = False
    exit_code: int | None = None
    error: str | None = None
    error_code: str | None = None
    warnings: list[str] = []
    hints: list[str] = []
    created: datetime = Field(default_factory=_now)
    started: datetime | None = None
    finished: datetime | None = None
    stage_pgid: int | None = Field(
        default=None, description="Process group of the running stage (orphan cleanup, KAN-82)."
    )
    stage_started: int | None = Field(
        default=None, description="Start time (clock ticks) of that process: pid reuse check."
    )


class JobEvent(BaseModel):
    """Progress event as sent over SSE (event name = ``type``, id = ``seq``)."""

    seq: int = 0
    job_id: str
    type: EventType
    status: JobStatus
    stage: str | None = None
    stage_status: StageStatus | None = None
    stage_index: int | None = Field(default=None, description="0-based index in the job.")
    stage_count: int
    percent: float
    warnings: list[str] = []
    hints: list[str] = []
    error: str | None = None
    error_code: str | None = None
    at: datetime = Field(default_factory=_now, description="When the event was written (UTC).")
    remaining_s: float | None = Field(
        default=None,
        ge=0,
        description="Estimated seconds until the job ends, as of ``at`` (``running`` stage "
        "events: at the stage start and updated from its progress; KAN-53, KAN-93). None: "
        "unknown.",
    )
    stage_percent: float | None = Field(
        default=None,
        ge=0,
        le=100,
        description="Done percent of the running stage from its progress file (KAN-93); None: "
        "the stage reports no progress.",
    )
    stage_started: datetime | None = Field(
        default=None, description="When the running stage started (UTC; ``running`` events)."
    )


def new_job_id() -> str:
    return uuid.uuid4().hex[:12]


class JobStore:
    """All reads and writes of jobs and events."""

    def __init__(self, path: Path) -> None:
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.executescript(_SCHEMA)
            self._add_status_column(conn)

    @staticmethod
    def _add_status_column(conn: sqlite3.Connection) -> None:
        """``status`` as indexed column next to the JSON (job listing without parsing all rows).

        The JSON stays the source of truth; databases of KAN-52 get the column filled once.
        """
        columns = {row[1] for row in conn.execute("PRAGMA table_info(jobs)")}
        if "status" not in columns:
            conn.execute("ALTER TABLE jobs ADD COLUMN status TEXT")
        # Rows without status (new column, or a crash before the backfill ended) are filled.
        for job_id, data in conn.execute("SELECT id, data FROM jobs WHERE status IS NULL"):
            conn.execute(
                "UPDATE jobs SET status = ? WHERE id = ?",
                (Job.model_validate_json(data).status, job_id),
            )
        conn.execute("CREATE INDEX IF NOT EXISTS jobs_status ON jobs (status, created)")

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        """One connection per operation; the ``with`` block is one transaction.

        ``secure_delete``: deleted rows (scan ids are slugs of names) are overwritten on disk
        instead of staying readable in free pages (KAN-63).
        """
        with closing(sqlite3.connect(self.path, timeout=_BUSY_TIMEOUT_S)) as conn:
            conn.execute("PRAGMA secure_delete=ON")
            with conn:
                yield conn

    def add(self, job: Job, event: JobEvent | None = None) -> Job:
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO jobs (id, scan_id, created, status, data) VALUES (?, ?, ?, ?, ?)",
                (job.id, job.scan_id, job.created.isoformat(), job.status, job.model_dump_json()),
            )
            if event is not None:
                self._insert_event(conn, event)
        return job

    def get(self, job_id: str) -> Job | None:
        with self._connect() as conn:
            row = conn.execute("SELECT data FROM jobs WHERE id = ?", (job_id,)).fetchone()
        return None if row is None else Job.model_validate_json(row[0])

    def jobs(self, scan_id: str | None = None, status: JobStatus | None = None) -> list[Job]:
        """Jobs, newest first; optionally only those of one scan and/or one status."""
        conditions: list[str] = []
        args: list[str] = []
        if scan_id is not None:
            conditions.append("scan_id = ?")
            args.append(scan_id)
        if status is not None:
            conditions.append("status = ?")
            args.append(status)
        where = f" WHERE {' AND '.join(conditions)}" if conditions else ""
        with self._connect() as conn:
            rows = conn.execute(
                f"SELECT data FROM jobs{where} ORDER BY created DESC, rowid DESC", args
            ).fetchall()
        return [Job.model_validate_json(row[0]) for row in rows]

    def delete_jobs(self, scan_id: str) -> int:
        """Remove all jobs of ``scan_id`` and their events (scan deleted); returns the count."""
        with self._connect() as conn:
            conn.execute(
                "DELETE FROM job_events WHERE job_id IN (SELECT id FROM jobs WHERE scan_id = ?)",
                (scan_id,),
            )
            count = conn.execute("DELETE FROM jobs WHERE scan_id = ?", (scan_id,)).rowcount
        self._truncate_wal()
        return count

    def _truncate_wal(self) -> None:
        """Write the WAL back (deleted rows overwritten) and empty it (KAN-63).

        A concurrent reader (job list, event stream) makes the checkpoint busy; it is retried
        briefly (short busy timeout: the queue lock is held), then the remaining frames are left
        to SQLite's own checkpoints.
        """
        with closing(sqlite3.connect(self.path, timeout=_CHECKPOINT_WAIT_S)) as conn:
            for attempt in range(_CHECKPOINT_TRIES):
                busy = conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0]
                if not busy:
                    return
                time.sleep(_CHECKPOINT_WAIT_S * (attempt + 1))
        log.warning("job_wal_not_truncated")

    def save(self, job: Job, event: JobEvent | None = None) -> Job:
        """Store the new state of ``job`` (and its event) atomically."""
        with self._connect() as conn:
            conn.execute(
                "UPDATE jobs SET status = ?, data = ? WHERE id = ?",
                (job.status, job.model_dump_json(), job.id),
            )
            if event is not None:
                self._insert_event(conn, event)
        return job

    def claim_next(self) -> Job | None:
        """Oldest queued job, already switched to ``running`` (no event yet)."""
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT data FROM jobs WHERE status = 'queued' ORDER BY created, rowid LIMIT 1"
            ).fetchone()
            if row is None:
                return None
            job = Job.model_validate_json(row[0])
            job.status = "running"
            job.started = job.started or _now()
            conn.execute(
                "UPDATE jobs SET status = ?, data = ? WHERE id = ?",
                (job.status, job.model_dump_json(), job.id),
            )
            return job

    def events_after(self, job_id: str, seq: int) -> list[JobEvent]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT seq, data FROM job_events WHERE job_id = ? AND seq > ? ORDER BY seq",
                (job_id, seq),
            ).fetchall()
        return [JobEvent.model_validate({**json.loads(data), "seq": s}) for s, data in rows]

    @staticmethod
    def _insert_event(conn: sqlite3.Connection, event: JobEvent) -> None:
        conn.execute(
            "INSERT INTO job_events (job_id, data) VALUES (?, ?)",
            (event.job_id, event.model_dump_json(exclude={"seq"})),
        )
