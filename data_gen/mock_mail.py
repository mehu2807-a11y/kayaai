"""
Mock mail and external order server for durable, idempotent execution.

Records every sent message and placed order with full metadata and idempotency keys.
Supports checking whether an idempotency key has already been processed,
via either direct SQLite adapter or HTTP client (port 8025).
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Optional

import httpx

from engine.outbox import MockServer


@dataclass
class MailMessage:
    """A message recorded by the mock mail server."""

    message_id: str
    job_id: str
    recipient: str
    subject: str
    body: str
    ts_sim: int
    idem_key: str
    created_at: str = field(default_factory=lambda: datetime.now(UTC).isoformat())


@dataclass
class IdempotencyRecord:
    """Record of a processed idempotency key."""

    idem_key: str
    action_type: str
    success: bool
    result_payload: dict[str, Any]
    error: Optional[str] = None
    processed_at: str = field(default_factory=lambda: datetime.now(UTC).isoformat())


class MockMailServer:
    """
    Mock external gateway with SQLite persistence and idempotency support.

    Records all sent emails and placed orders and answers idempotency checks.
    """

    def __init__(self, db_path: str | Path = "./data/mock_mail.db"):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_db()
        self._message_counter = self._get_message_count()
        self._order_counter = self._get_order_count()

    def _init_db(self) -> None:
        with self._conn() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS messages (
                    message_id TEXT PRIMARY KEY,
                    job_id TEXT NOT NULL,
                    recipient TEXT NOT NULL,
                    subject TEXT NOT NULL,
                    body TEXT NOT NULL,
                    ts_sim INTEGER NOT NULL,
                    idem_key TEXT NOT NULL,
                    created_at TEXT NOT NULL
                )
            """
            )
            conn.execute("CREATE INDEX IF NOT EXISTS idx_messages_job_id ON messages(job_id)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_messages_idem_key ON messages(idem_key)")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS orders (
                    order_id TEXT PRIMARY KEY,
                    job_id TEXT NOT NULL,
                    vendor_email TEXT NOT NULL,
                    item_id TEXT NOT NULL,
                    quantity INTEGER NOT NULL,
                    notes TEXT NOT NULL,
                    ts_sim INTEGER NOT NULL,
                    idem_key TEXT NOT NULL,
                    created_at TEXT NOT NULL
                )
            """
            )
            conn.execute("CREATE INDEX IF NOT EXISTS idx_orders_job_id ON orders(job_id)")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS idempotency_records (
                    idem_key TEXT PRIMARY KEY,
                    action_type TEXT NOT NULL,
                    success INTEGER NOT NULL,
                    result_payload TEXT NOT NULL,
                    error TEXT,
                    processed_at TEXT NOT NULL
                )
            """
            )
            conn.commit()

    @contextmanager
    def _conn(self):
        conn = sqlite3.connect(self.db_path, timeout=30.0)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
        finally:
            conn.close()

    def _get_message_count(self) -> int:
        with self._conn() as conn:
            row = conn.execute("SELECT COUNT(*) FROM messages").fetchone()
            return int(row[0]) if row else 0

    def _get_order_count(self) -> int:
        with self._conn() as conn:
            row = conn.execute("SELECT COUNT(*) FROM orders").fetchone()
            return int(row[0]) if row else 0

    def send_email(
        self,
        idem_key: str,
        job_id: str,
        recipient: str,
        subject: str,
        body: str,
        ts_sim: int,
    ) -> dict[str, Any]:
        """Send an email through the mock server idempotently."""
        existing = self.check_idempotency(idem_key)
        if existing is not None:
            return {
                "success": existing["success"],
                "result_payload": existing["result_payload"],
                "error": existing["error"],
                "duplicate": True,
            }

        with self._conn() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT success, result_payload, error FROM idempotency_records WHERE idem_key = ?",
                (idem_key,),
            ).fetchone()
            if row is not None:
                conn.rollback()
                return {
                    "success": bool(row["success"]),
                    "result_payload": json.loads(row["result_payload"]),
                    "error": row["error"],
                    "duplicate": True,
                }
            cnt_row = conn.execute("SELECT COUNT(*) FROM messages").fetchone()
            self._message_counter = (int(cnt_row[0]) if cnt_row else 0) + 1
            message_id = f"msg-{self._message_counter:06d}"
            created_at = datetime.now(UTC).isoformat()

            conn.execute(
                """
                INSERT INTO messages (message_id, job_id, recipient, subject, body, ts_sim, idem_key, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (message_id, job_id, recipient, subject, body, ts_sim, idem_key, created_at),
            )
            result_payload = {
                "message_id": message_id,
                "recipient": recipient,
                "subject": subject,
            }
            conn.execute(
                """
                INSERT INTO idempotency_records (idem_key, action_type, success, result_payload, error, processed_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (idem_key, "send_email", 1, json.dumps(result_payload), None, created_at),
            )
            conn.commit()

        return {
            "success": True,
            "result_payload": result_payload,
            "error": None,
            "duplicate": False,
        }

    def place_order(
        self,
        idem_key: str,
        job_id: str,
        vendor_email: str,
        item_id: str,
        quantity: int = 1,
        notes: str = "",
        ts_sim: int = 0,
    ) -> dict[str, Any]:
        """Place a rush/replacement order idempotently."""
        existing = self.check_idempotency(idem_key)
        if existing is not None:
            return {
                "success": existing["success"],
                "result_payload": existing["result_payload"],
                "error": existing["error"],
                "duplicate": True,
            }

        with self._conn() as conn:
            conn.execute("BEGIN IMMEDIATE")
            cnt_row = conn.execute("SELECT COUNT(*) FROM orders").fetchone()
            self._order_counter = (int(cnt_row[0]) if cnt_row else 0) + 1
            order_id = f"ord-{self._order_counter:06d}"
            created_at = datetime.now(UTC).isoformat()
            conn.execute(
                """
                INSERT INTO orders (order_id, job_id, vendor_email, item_id, quantity, notes, ts_sim, idem_key, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (order_id, job_id, vendor_email, item_id, quantity, notes, ts_sim, idem_key, created_at),
            )
            result_payload = {
                "order_id": order_id,
                "item_id": item_id,
                "vendor_email": vendor_email,
                "quantity": quantity,
            }
            conn.execute(
                """
                INSERT INTO idempotency_records (idem_key, action_type, success, result_payload, error, processed_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (idem_key, "place_order", 1, json.dumps(result_payload), None, created_at),
            )
            conn.commit()
        return {
            "success": True,
            "result_payload": result_payload,
            "error": None,
            "duplicate": False,
        }

    def check_idempotency(self, idem_key: str) -> Optional[dict[str, Any]]:
        """Check if an idempotency key has already been processed."""
        with self._conn() as conn:
            row = conn.execute(
                """
                SELECT idem_key, action_type, success, result_payload, error
                FROM idempotency_records WHERE idem_key = ?
                """,
                (idem_key,),
            ).fetchone()
            if row:
                return {
                    "success": bool(row["success"]),
                    "result_payload": json.loads(row["result_payload"]),
                    "error": row["error"],
                }
        return None

    def get_messages(self, job_id: Optional[str] = None) -> list[MailMessage]:
        """Get all messages, optionally filtered by job_id."""
        with self._conn() as conn:
            if job_id:
                rows = conn.execute(
                    """
                    SELECT message_id, job_id, recipient, subject, body, ts_sim, idem_key, created_at
                    FROM messages WHERE job_id = ? ORDER BY ts_sim, message_id
                    """,
                    (job_id,),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT message_id, job_id, recipient, subject, body, ts_sim, idem_key, created_at
                    FROM messages ORDER BY ts_sim, message_id
                    """
                ).fetchall()

            return [
                MailMessage(
                    message_id=row["message_id"],
                    job_id=row["job_id"],
                    recipient=row["recipient"],
                    subject=row["subject"],
                    body=row["body"],
                    ts_sim=row["ts_sim"],
                    idem_key=row["idem_key"],
                    created_at=row["created_at"],
                )
                for row in rows
            ]

    def get_message_count(self, job_id: Optional[str] = None) -> int:
        with self._conn() as conn:
            if job_id:
                row = conn.execute("SELECT COUNT(*) FROM messages WHERE job_id = ?", (job_id,)).fetchone()
            else:
                row = conn.execute("SELECT COUNT(*) FROM messages").fetchone()
            return int(row[0]) if row else 0

    def get_order_count(self, job_id: Optional[str] = None) -> int:
        with self._conn() as conn:
            if job_id:
                row = conn.execute("SELECT COUNT(*) FROM orders WHERE job_id = ?", (job_id,)).fetchone()
            else:
                row = conn.execute("SELECT COUNT(*) FROM orders").fetchone()
            return int(row[0]) if row else 0

    def get_duplicate_count(self) -> int:
        with self._conn() as conn:
            rows = conn.execute(
                """
                SELECT idem_key, COUNT(*) as cnt FROM messages
                GROUP BY idem_key HAVING cnt > 1
                """
            ).fetchall()
            return sum(int(row["cnt"]) - 1 for row in rows)

    def reset(self) -> None:
        with self._conn() as conn:
            conn.execute("DELETE FROM messages")
            conn.execute("DELETE FROM orders")
            conn.execute("DELETE FROM idempotency_records")
            conn.commit()
        self._message_counter = 0
        self._order_counter = 0


class MockMailServerAdapter(MockServer):
    """Adapter connecting Outbox.execute(...) to MockMailServer SQLite persistence."""

    def __init__(self, mail_server: MockMailServer):
        self.mail = mail_server

    def execute(self, idem_key: str, action_type: str, payload: dict[str, Any]) -> dict[str, Any]:
        if action_type == "send_email":
            res = self.mail.send_email(
                idem_key=idem_key,
                job_id=str(payload.get("job_id", "unknown")),
                recipient=str(payload.get("recipient") or payload.get("target") or ""),
                subject=str(payload.get("subject", "Follow-up")),
                body=str(payload.get("body", "")),
                ts_sim=int(payload.get("ts_sim", 0)),
            )
            return res["result_payload"]
        if action_type == "place_order":
            res = self.mail.place_order(
                idem_key=idem_key,
                job_id=str(payload.get("job_id", "unknown")),
                vendor_email=str(payload.get("recipient") or payload.get("target") or ""),
                item_id=str(payload.get("item_id", "")),
                quantity=int(payload.get("quantity", 1)),
                notes=str(payload.get("notes", "")),
                ts_sim=int(payload.get("ts_sim", 0)),
            )
            return res["result_payload"]
        raise ValueError(f"Unsupported outbox action_type: {action_type}")

    def check_idempotency(self, idem_key: str) -> Optional[dict[str, Any]]:
        return self.mail.check_idempotency(idem_key)


class HTTPMockMailClient(MockServer):
    """HTTP client adapter talking to standalone MockMailServer container on port 8025."""

    def __init__(self, host: str = "localhost", port: int = 8025, timeout: float = 5.0):
        self.base_url = f"http://{host}:{port}"
        self.timeout = timeout

    def execute(self, idem_key: str, action_type: str, payload: dict[str, Any]) -> dict[str, Any]:
        if action_type == "send_email":
            body = {
                "idem_key": idem_key,
                "job_id": payload.get("job_id", "unknown"),
                "recipient": payload.get("recipient") or payload.get("target") or "",
                "subject": payload.get("subject", "Follow-up"),
                "body": payload.get("body", ""),
                "ts_sim": int(payload.get("ts_sim", 0)),
            }
            resp = httpx.post(f"{self.base_url}/send", json=body, timeout=self.timeout)
            resp.raise_for_status()
            return resp.json()["result_payload"]
        if action_type == "place_order":
            body = {
                "idem_key": idem_key,
                "job_id": payload.get("job_id", "unknown"),
                "vendor_email": payload.get("recipient") or payload.get("target") or "",
                "item_id": payload.get("item_id", ""),
                "quantity": int(payload.get("quantity", 1)),
                "notes": payload.get("notes", ""),
                "ts_sim": int(payload.get("ts_sim", 0)),
            }
            resp = httpx.post(f"{self.base_url}/place_order", json=body, timeout=self.timeout)
            resp.raise_for_status()
            return resp.json()["result_payload"]
        raise ValueError(f"Unsupported outbox action_type: {action_type}")

    def check_idempotency(self, idem_key: str) -> Optional[dict[str, Any]]:
        resp = httpx.post(f"{self.base_url}/check", json={"idem_key": idem_key}, timeout=self.timeout)
        resp.raise_for_status()
        return resp.json()


_server: Optional[MockMailServer] = None


def get_server() -> MockMailServer:
    """Get the global mock mail server instance."""
    global _server
    if _server is None:
        _server = MockMailServer()
    return _server


def make_mail_handler(server: MockMailServer):
    """Build an HTTP request handler backed by a ``MockMailServer`` instance."""
    import http.server

    class MailHandler(http.server.BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            content_length = int(self.headers["Content-Length"])
            post_data = self.rfile.read(content_length)
            data = json.loads(post_data.decode("utf-8"))

            if self.path == "/send":
                result: Any = server.send_email(
                    idem_key=data["idem_key"],
                    job_id=data["job_id"],
                    recipient=data["recipient"],
                    subject=data["subject"],
                    body=data["body"],
                    ts_sim=data["ts_sim"],
                )
            elif self.path == "/place_order":
                result = server.place_order(
                    idem_key=data["idem_key"],
                    job_id=data["job_id"],
                    vendor_email=data["vendor_email"],
                    item_id=data["item_id"],
                    quantity=int(data.get("quantity", 1)),
                    notes=data.get("notes", ""),
                    ts_sim=int(data.get("ts_sim", 0)),
                )
            elif self.path == "/check":
                result = server.check_idempotency(data["idem_key"])
            elif self.path == "/messages":
                result = [vars(m) for m in server.get_messages(data.get("job_id"))]
            else:
                self.send_response(404)
                self.end_headers()
                return

            self.send_response(200)
            self.send_header("Content-type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps(result).encode("utf-8"))

        def log_message(self, format: str, *args: Any) -> None:
            pass

    return MailHandler


def main() -> None:
    """Run the mock mail server as a standalone HTTP process."""
    import os
    import socketserver

    port = int(os.environ.get("MOCK_MAIL_PORT", "8025"))
    db_path = os.environ.get("MOCK_MAIL_DB_PATH", "/var/mail/mock_mail.db")
    server = MockMailServer(db_path=db_path)
    handler = make_mail_handler(server)

    with socketserver.TCPServer(("", port), handler) as httpd:
        print(f"Mock mail server running on port {port}")
        httpd.serve_forever()


if __name__ == "__main__":
    main()
