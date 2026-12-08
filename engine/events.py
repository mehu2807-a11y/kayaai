"""
Event sourcing infrastructure for Unattended Week.

The append-only SQLite event store is the single source of truth.
All state transitions are represented as events, chained with SHA-256 and HMAC-SHA256.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import sqlite3
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Generator, Optional

from engine.audit import GENESIS, derive_audit_key, scrub_secrets, sign_digest


@dataclass(frozen=True)
class Event:
    """Represents a single event in the event store."""

    seq: int
    ts_sim: int
    job_id: str
    type: str
    payload_json: str
    idem_key: Optional[str] = None
    prev_hash: Optional[str] = None
    hash: Optional[str] = None
    sig: Optional[str] = None

    def to_tuple(self) -> tuple:
        return (self.ts_sim, self.job_id, self.type, self.payload_json, self.idem_key)

    @classmethod
    def from_row(cls, row: tuple) -> Event:
        return cls(
            seq=row[0],
            ts_sim=row[1],
            job_id=row[2],
            type=row[3],
            payload_json=row[4],
            idem_key=row[5],
            prev_hash=row[6] if len(row) > 6 else None,
            hash=row[7] if len(row) > 7 else None,
            sig=row[8] if len(row) > 8 else None,
        )


def _event_digest(
    *,
    job_id: str,
    ts_sim: int,
    event_type: str,
    payload_json: str,
    idem_key: Optional[str],
    prev_hash: str,
) -> str:
    canonical = deterministic_json_dumps(
        {
            "job_id": job_id,
            "ts_sim": ts_sim,
            "type": event_type,
            "payload_json": payload_json,
            "idem_key": idem_key,
            "prev_hash": prev_hash,
        }
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _scrub_payload_json(payload_json: str) -> str:
    try:
        parsed = json.loads(payload_json)
    except (json.JSONDecodeError, TypeError):
        return payload_json
    cleaned = scrub_secrets(parsed)
    if cleaned == parsed:
        return payload_json
    return json.dumps(cleaned, sort_keys=True)


class EventStore:
    """
    Append-only SQLite event store with per-job hash/HMAC chain and idempotency.

    Events are never modified or deleted once written.
    """

    def __init__(self, db_path: str | Path, hmac_key: Optional[bytes] = None):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._hmac_key = hmac_key if hmac_key is not None else derive_audit_key()
        self._init_db()

    def _init_db(self) -> None:
        with self._conn() as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS events (
                    seq INTEGER PRIMARY KEY,
                    ts_sim INTEGER NOT NULL,
                    job_id TEXT NOT NULL,
                    type TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    idem_key TEXT,
                    prev_hash TEXT,
                    hash TEXT,
                    sig TEXT,
                    created_at REAL DEFAULT (strftime('%s', 'now'))
                )
            """
            )
            existing_cols = {
                row["name"] for row in conn.execute("PRAGMA table_info(events)").fetchall()
            }
            for col in ("prev_hash", "hash", "sig"):
                if col not in existing_cols:
                    conn.execute(f"ALTER TABLE events ADD COLUMN {col} TEXT")

            conn.execute("CREATE INDEX IF NOT EXISTS idx_events_job_id ON events(job_id)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_events_idem_key ON events(idem_key)")
            conn.execute(
                """
                CREATE UNIQUE INDEX IF NOT EXISTS idx_events_job_type_idem
                ON events(job_id, type, idem_key)
                WHERE idem_key IS NOT NULL
            """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS projections (
                    name TEXT NOT NULL,
                    job_id TEXT NOT NULL,
                    checksum TEXT NOT NULL,
                    updated_at REAL DEFAULT (strftime('%s', 'now')),
                    PRIMARY KEY (name, job_id)
                )
            """
            )
            conn.commit()

    @contextmanager
    def _conn(self) -> Generator[sqlite3.Connection, None, None]:
        conn = sqlite3.connect(self.db_path, timeout=30.0)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
        finally:
            conn.close()

    def _append_one_in_tx(
        self,
        conn: sqlite3.Connection,
        event: Event,
        prev_hashes: dict[str, str],
    ) -> int:
        safe_payload = _scrub_payload_json(event.payload_json)
        if event.idem_key is not None:
            existing = conn.execute(
                """
                SELECT seq FROM events
                WHERE job_id = ? AND type = ? AND idem_key = ?
                LIMIT 1
                """,
                (event.job_id, event.type, event.idem_key),
            ).fetchone()
            if existing is not None:
                return int(existing["seq"])

        prev_hash = prev_hashes.get(event.job_id)
        if prev_hash is None:
            tail = conn.execute(
                """
                SELECT hash FROM events
                WHERE job_id = ?
                ORDER BY seq DESC
                LIMIT 1
                """,
                (event.job_id,),
            ).fetchone()
            prev_hash = tail["hash"] if tail and tail["hash"] else GENESIS

        digest = _event_digest(
            job_id=event.job_id,
            ts_sim=event.ts_sim,
            event_type=event.type,
            payload_json=safe_payload,
            idem_key=event.idem_key,
            prev_hash=prev_hash,
        )
        sig = sign_digest(digest, self._hmac_key)
        cursor = conn.execute(
            """
            INSERT INTO events (seq, ts_sim, job_id, type, payload_json, idem_key, prev_hash, hash, sig)
            VALUES (NULL, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                event.ts_sim,
                event.job_id,
                event.type,
                safe_payload,
                event.idem_key,
                prev_hash,
                digest,
                sig,
            ),
        )
        prev_hashes[event.job_id] = digest
        return int(cursor.lastrowid)

    def append(self, event: Event) -> int:
        """Append an event idempotently to the store and hash-chain it. Returns sequence number."""
        with self._conn() as conn:
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.execute("BEGIN IMMEDIATE")
            seq = self._append_one_in_tx(conn, event, {})
            conn.commit()
            return seq

    def append_batch(self, events: list[Event]) -> list[int]:
        """Append multiple events idempotently inside a single atomic transaction."""
        if not events:
            return []
        seqs: list[int] = []
        prev_hashes: dict[str, str] = {}
        with self._conn() as conn:
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.execute("BEGIN IMMEDIATE")
            for ev in events:
                seqs.append(self._append_one_in_tx(conn, ev, prev_hashes))
            conn.commit()
            return seqs

    def get_events(self, job_id: str, after_seq: int = 0) -> list[Event]:
        """Get all events for a job after a given sequence number."""
        with self._conn() as conn:
            rows = conn.execute(
                """
                SELECT seq, ts_sim, job_id, type, payload_json, idem_key, prev_hash, hash, sig
                FROM events
                WHERE job_id = ? AND seq > ?
                ORDER BY seq ASC
                """,
                (job_id, after_seq),
            ).fetchall()
            return [Event.from_row(tuple(row)) for row in rows]

    def get_all_events(self, job_id: str) -> list[Event]:
        """Get all events for a job in sequence order."""
        return self.get_events(job_id, after_seq=0)

    def get_last_seq(self, job_id: str) -> int:
        """Get the last sequence number for a job."""
        with self._conn() as conn:
            row = conn.execute("SELECT MAX(seq) FROM events WHERE job_id = ?", (job_id,)).fetchone()
            return int(row[0]) if row and row[0] is not None else 0

    def get_event_by_idem_key(self, idem_key: str) -> Optional[Event]:
        """Find an event by its idempotency key."""
        with self._conn() as conn:
            row = conn.execute(
                """
                SELECT seq, ts_sim, job_id, type, payload_json, idem_key, prev_hash, hash, sig
                FROM events
                WHERE idem_key = ?
                ORDER BY seq DESC
                LIMIT 1
                """,
                (idem_key,),
            ).fetchone()
            return Event.from_row(tuple(row)) if row else None

    def verify_chain(self, job_id: str) -> tuple[bool, str]:
        """Verify SHA-256 chain and HMAC-SHA256 signatures for all events of a job."""
        events = self.get_all_events(job_id)
        if not events:
            return True, "intact: 0 events"
        prev = GENESIS
        for idx, ev in enumerate(events):
            if ev.prev_hash != prev:
                return False, f"seq={ev.seq} (index {idx}): prev_hash mismatch"
            expected_digest = _event_digest(
                job_id=ev.job_id,
                ts_sim=ev.ts_sim,
                event_type=ev.type,
                payload_json=ev.payload_json,
                idem_key=ev.idem_key,
                prev_hash=prev,
            )
            if ev.hash != expected_digest:
                return False, f"seq={ev.seq}: hash mismatch (tampered event)"
            expected_sig = sign_digest(expected_digest, self._hmac_key)
            if not hmac.compare_digest(str(ev.sig or ""), expected_sig):
                return False, f"seq={ev.seq}: HMAC signature mismatch"
            prev = expected_digest
        return True, f"intact: {len(events)} events verified"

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
                (name, job_id, checksum, time.time()),
            )
            conn.commit()

    def get_projection_checksum(self, name: str, job_id: str) -> Optional[str]:
        """Get a projection checksum."""
        with self._conn() as conn:
            row = conn.execute(
                "SELECT checksum FROM projections WHERE name = ? AND job_id = ?",
                (name, job_id),
            ).fetchone()
            return str(row[0]) if row else None


def deterministic_json_dumps(obj: Any) -> str:
    """Serialize to JSON with deterministic ordering for checksums."""
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def compute_checksum(data: str) -> str:
    """Compute SHA256 checksum of serialized data."""
    return hashlib.sha256(data.encode("utf-8")).hexdigest()


def make_idem_key(job_id: str, action_type: str, target: str, intent_version: int) -> str:
    """Create a stable idempotency key for an external action."""
    raw = f"{job_id}|{action_type}|{target}|{intent_version}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]
