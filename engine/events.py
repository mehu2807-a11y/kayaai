"""
Event sourcing infrastructure for Unattended Week.

The append-only SQLite event store is the single source of truth.
All state transitions are represented as events.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import time
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Generator, Optional

from pydantic import BaseModel, Field


@dataclass(frozen=True)
class Event:
    """Represents a single event in the event store."""
    seq: int
    ts_sim: int
    job_id: str
    type: str
    payload_json: str
    idem_key: Optional[str] = None

    def to_tuple(self) -> tuple:
        # Return tuple without seq for auto-increment
        return (self.ts_sim, self.job_id, self.type, self.payload_json, self.idem_key)

    @classmethod
    def from_row(cls, row: tuple) -> Event:
        # row: (seq, ts_sim, job_id, type, payload_json, idem_key)
        return cls(seq=row[0], ts_sim=row[1], job_id=row[2], type=row[3], payload_json=row[4], idem_key=row[5])


class EventStore:
    """
    Append-only SQLite event store.

    Events are never modified or deleted once written.
    Sequence numbers are deterministic within a given event history.
    """

    def __init__(self, db_path: str | Path):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_db()

    def _init_db(self) -> None:
        with self._conn() as conn:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS events (
                    seq INTEGER PRIMARY KEY,
                    ts_sim INTEGER NOT NULL,
                    job_id TEXT NOT NULL,
                    type TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    idem_key TEXT,
                    created_at REAL DEFAULT (strftime('%s', 'now'))
                )
            """)
            conn.execute("""
                CREATE INDEX IF NOT EXISTS idx_events_job_id ON events(job_id)
            """)
            conn.execute("""
                CREATE INDEX IF NOT EXISTS idx_events_idem_key ON events(idem_key)
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS projections (
                    name TEXT NOT NULL,
                    job_id TEXT NOT NULL,
                    checksum TEXT NOT NULL,
                    updated_at REAL DEFAULT (strftime('%s', 'now')),
                    PRIMARY KEY (name, job_id)
                )
            """)
            conn.commit()

    @contextmanager
    def _conn(self) -> Generator[sqlite3.Connection, None, None]:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
        finally:
            conn.close()

    def append(self, event: Event) -> int:
        """Append an event to the store. Returns the sequence number."""
        with self._conn() as conn:
            # Use NULL for seq to let SQLite auto-increment
            cursor = conn.execute(
                """
                INSERT INTO events (seq, ts_sim, job_id, type, payload_json, idem_key)
                VALUES (NULL, ?, ?, ?, ?, ?)
                """,
                (event.ts_sim, event.job_id, event.type, event.payload_json, event.idem_key)
            )
            conn.commit()
            return cursor.lastrowid

    def get_events(self, job_id: str, after_seq: int = 0) -> list[Event]:
        """Get all events for a job after a given sequence number."""
        with self._conn() as conn:
            rows = conn.execute(
                """
                SELECT seq, ts_sim, job_id, type, payload_json, idem_key
                FROM events
                WHERE job_id = ? AND seq > ?
                ORDER BY seq ASC
                """,
                (job_id, after_seq)
            ).fetchall()
            return [Event.from_row(row) for row in rows]

    def get_all_events(self, job_id: str) -> list[Event]:
        """Get all events for a job in sequence order."""
        return self.get_events(job_id, after_seq=0)

    def get_last_seq(self, job_id: str) -> int:
        """Get the last sequence number for a job."""
        with self._conn() as conn:
            row = conn.execute(
                "SELECT MAX(seq) FROM events WHERE job_id = ?",
                (job_id,)
            ).fetchone()
            return row[0] if row and row[0] is not None else 0

    def get_event_by_idem_key(self, idem_key: str) -> Optional[Event]:
        """Find an event by its idempotency key."""
        with self._conn() as conn:
            row = conn.execute(
                """
                SELECT seq, ts_sim, job_id, type, payload_json, idem_key
                FROM events
                WHERE idem_key = ?
                ORDER BY seq DESC
                LIMIT 1
                """,
                (idem_key,)
            ).fetchone()
            return Event.from_row(row) if row else None

    def save_projection_checksum(self, name: str, job_id: str, checksum: str) -> None:
        """Save or update a projection checksum."""
        with self._conn() as conn:
            conn.execute(
                """
                INSERT INTO projections (name, job_id, checksum, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(name, job_id) DO UPDATE SET
                    checksum = excluded.checksum,
                    updated_at = excluded.updated_at
                """,
                (name, job_id, checksum, time.time())
            )
            conn.commit()

    def get_projection_checksum(self, name: str, job_id: str) -> Optional[str]:
        """Get a projection checksum."""
        with self._conn() as conn:
            row = conn.execute(
                "SELECT checksum FROM projections WHERE name = ? AND job_id = ?",
                (name, job_id)
            ).fetchone()
            return row[0] if row else None


def deterministic_json_dumps(obj: Any) -> str:
    """Serialize to JSON with deterministic ordering for checksums."""
    return json.dumps(obj, sort_keys=True, separators=(',', ':'), ensure_ascii=False)


def compute_checksum(data: str) -> str:
    """Compute SHA256 checksum of serialized data."""
    return hashlib.sha256(data.encode('utf-8')).hexdigest()


def make_idem_key(job_id: str, action_type: str, target: str, intent_version: int) -> str:
    """Create a stable idempotency key for an external action."""
    raw = f"{job_id}|{action_type}|{target}|{intent_version}"
    return hashlib.sha256(raw.encode('utf-8')).hexdigest()[:32]