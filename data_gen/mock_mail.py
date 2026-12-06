"""
Mock mail server for testing email sending.

Records every sent message with full metadata and idempotency keys.
Supports checking if an idempotency key has already been processed.
Persists to SQLite for durability across process restarts.
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, UTC
from pathlib import Path
from typing import Any, Optional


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
    Mock mail server with idempotency support.

    Records all sent messages and can answer whether an idempotency
    key has already been processed. Persists to SQLite for durability.
    """

    def __init__(self, db_path: str | Path = "./data/mock_mail.db"):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_db()
        self._message_counter = self._get_message_count()

    def _init_db(self) -> None:
        with self._conn() as conn:
            conn.execute("""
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
            """)
            conn.execute("""
                CREATE INDEX IF NOT EXISTS idx_messages_job_id ON messages(job_id)
            """)
            conn.execute("""
                CREATE INDEX IF NOT EXISTS idx_messages_idem_key ON messages(idem_key)
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS idempotency_records (
                    idem_key TEXT PRIMARY KEY,
                    action_type TEXT NOT NULL,
                    success INTEGER NOT NULL,
                    result_payload TEXT NOT NULL,
                    error TEXT,
                    processed_at TEXT NOT NULL
                )
            """)
            conn.commit()

    @contextmanager
    def _conn(self):
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
        finally:
            conn.close()

    def _get_message_count(self) -> int:
        with self._conn() as conn:
            row = conn.execute("SELECT COUNT(*) FROM messages").fetchone()
            return row[0] if row else 0

    def send_email(
        self,
        idem_key: str,
        job_id: str,
        recipient: str,
        subject: str,
        body: str,
        ts_sim: int
    ) -> dict[str, Any]:
        """
        Send an email through the mock server.

        Records the message and returns the result.
        Idempotency key prevents duplicate sends.
        """
        # Check idempotency
        existing = self.check_idempotency(idem_key)
        if existing is not None:
            return {
                "success": existing["success"],
                "result_payload": existing["result_payload"],
                "error": existing["error"],
                "duplicate": True
            }

        # Create message
        self._message_counter += 1
        message_id = f"msg-{self._message_counter:06d}"

        message = MailMessage(
            message_id=message_id,
            job_id=job_id,
            recipient=recipient,
            subject=subject,
            body=body,
            ts_sim=ts_sim,
            idem_key=idem_key
        )

        with self._conn() as conn:
            conn.execute("""
                INSERT INTO messages (message_id, job_id, recipient, subject, body, ts_sim, idem_key, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                message.message_id, message.job_id, message.recipient,
                message.subject, message.body, message.ts_sim,
                message.idem_key, message.created_at
            ))

            # Record idempotency
            result_payload = {
                "message_id": message_id,
                "recipient": recipient,
                "subject": subject
            }
            conn.execute("""
                INSERT INTO idempotency_records (idem_key, action_type, success, result_payload, error, processed_at)
                VALUES (?, ?, ?, ?, ?, ?)
            """, (
                idem_key, "send_email", 1,
                json.dumps(result_payload), None, datetime.now(UTC).isoformat()
            ))
            conn.commit()

        return {
            "success": True,
            "result_payload": result_payload,
            "error": None,
            "duplicate": False
        }

    def check_idempotency(self, idem_key: str) -> Optional[dict[str, Any]]:
        """Check if an idempotency key has already been processed."""
        with self._conn() as conn:
            row = conn.execute("""
                SELECT idem_key, action_type, success, result_payload, error
                FROM idempotency_records WHERE idem_key = ?
            """, (idem_key,)).fetchone()

            if row:
                return {
                    "success": bool(row["success"]),
                    "result_payload": json.loads(row["result_payload"]),
                    "error": row["error"]
                }
        return None

    def get_messages(self, job_id: Optional[str] = None) -> list[MailMessage]:
        """Get all messages, optionally filtered by job_id."""
        with self._conn() as conn:
            if job_id:
                rows = conn.execute("""
                    SELECT message_id, job_id, recipient, subject, body, ts_sim, idem_key, created_at
                    FROM messages WHERE job_id = ? ORDER BY ts_sim
                """, (job_id,)).fetchall()
            else:
                rows = conn.execute("""
                    SELECT message_id, job_id, recipient, subject, body, ts_sim, idem_key, created_at
                    FROM messages ORDER BY ts_sim
                """).fetchall()

            return [
                MailMessage(
                    message_id=row["message_id"],
                    job_id=row["job_id"],
                    recipient=row["recipient"],
                    subject=row["subject"],
                    body=row["body"],
                    ts_sim=row["ts_sim"],
                    idem_key=row["idem_key"],
                    created_at=row["created_at"]
                )
                for row in rows
            ]

    def get_message_count(self, job_id: Optional[str] = None) -> int:
        """Get total message count."""
        with self._conn() as conn:
            if job_id:
                row = conn.execute("SELECT COUNT(*) FROM messages WHERE job_id = ?", (job_id,)).fetchone()
            else:
                row = conn.execute("SELECT COUNT(*) FROM messages").fetchone()
            return row[0] if row else 0

    def get_duplicate_count(self) -> int:
        """
        Count messages that were duplicate attempts.

        This checks if multiple messages have the same idempotency key.
        """
        with self._conn() as conn:
            rows = conn.execute("""
                SELECT idem_key, COUNT(*) as cnt FROM messages
                GROUP BY idem_key HAVING cnt > 1
            """).fetchall()
            return sum(row["cnt"] - 1 for row in rows)

    def reset(self) -> None:
        """Reset the server state (for testing)."""
        with self._conn() as conn:
            conn.execute("DELETE FROM messages")
            conn.execute("DELETE FROM idempotency_records")
            conn.commit()
        self._message_counter = 0


# Global instance for server mode
_server: Optional[MockMailServer] = None


def get_server() -> MockMailServer:
    """Get the global mock mail server instance."""
    global _server
    if _server is None:
        _server = MockMailServer()
    return _server


def main():
    """Run the mock mail server as a standalone HTTP process."""
    import http.server
    import socketserver

    PORT = 8025
    server = get_server()

    class MailHandler(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            content_length = int(self.headers['Content-Length'])
            post_data = self.rfile.read(content_length)
            data = json.loads(post_data.decode('utf-8'))

            if self.path == '/send':
                result = server.send_email(
                    idem_key=data['idem_key'],
                    job_id=data['job_id'],
                    recipient=data['recipient'],
                    subject=data['subject'],
                    body=data['body'],
                    ts_sim=data['ts_sim']
                )
                self.send_response(200)
                self.send_header('Content-type', 'application/json')
                self.end_headers()
                self.wfile.write(json.dumps(result).encode('utf-8'))

            elif self.path == '/check':
                result = server.check_idempotency(data['idem_key'])
                self.send_response(200)
                self.send_header('Content-type', 'application/json')
                self.end_headers()
                self.wfile.write(json.dumps(result).encode('utf-8'))

            elif self.path == '/messages':
                messages = [vars(m) for m in server.get_messages(data.get('job_id'))]
                self.send_response(200)
                self.send_header('Content-type', 'application/json')
                self.end_headers()
                self.wfile.write(json.dumps(messages).encode('utf-8'))

            else:
                self.send_response(404)
                self.end_headers()

        def log_message(self, format, *args):
            pass  # Suppress default logging

    with socketserver.TCPServer(("", PORT), MailHandler) as httpd:
        print(f"Mock mail server running on port {PORT}")
        httpd.serve_forever()


if __name__ == "__main__":
    main()