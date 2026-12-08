"""Tamper-evident hash-chained audit logging, secret scrubbing, and verification."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import sys
import threading
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

GENESIS = "0" * 64
_SKIP = frozenset({"hash", "sig"})
_SECRET_KEYS = frozenset(
    {"token", "password", "secret", "authorization", "api_key", "apikey", "auth_token", "bearer"}
)


def scrub_secrets(value: Any) -> Any:
    """Recursively redact sensitive keys before writing payloads to logs."""
    if isinstance(value, dict):
        cleaned: dict[str, Any] = {}
        for key, item in value.items():
            if str(key).lower() in _SECRET_KEYS:
                cleaned[key] = "[redacted]"
            else:
                cleaned[key] = scrub_secrets(item)
        return cleaned
    if isinstance(value, list):
        return [scrub_secrets(item) for item in value]
    return value


def derive_audit_key(explicit_key: str | None = None, *, strict: bool = False) -> bytes:
    """Derive HMAC-SHA256 key from configuration or environment.

    When strict=True (e.g., production server mode), refuses to fall back to a
    static development key if no secret is configured.
    """
    raw = (
        explicit_key
        or os.environ.get("AUDIT_HMAC_KEY", "")
        or os.environ.get("SENTINEL_BROKER_TOKEN", "")
        or os.environ.get("API_KEY", "")
    ).strip()
    if not raw:
        if strict:
            raise RuntimeError(
                "AUDIT_HMAC_KEY (or API_KEY) must be set when running in strict audit mode."
            )
        raw = "kaya-unattended-week-dev-audit-key"
    return hashlib.sha256(b"kaya-audit-v1\n" + raw.encode("utf-8")).digest()


def canonical_json(record: dict[str, Any]) -> str:
    """Serialize record deterministically without hash/sig fields."""
    body = {k: v for k, v in record.items() if k not in _SKIP}
    return json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)


def compute_record_digest(record: dict[str, Any]) -> str:
    """SHA-256 hex digest of a canonical record."""
    return hashlib.sha256(canonical_json(record).encode("utf-8")).hexdigest()


def sign_digest(digest: str, key: bytes) -> str:
    """HMAC-SHA256 signature over a hex digest."""
    return hmac.new(key, digest.encode("ascii"), hashlib.sha256).hexdigest()


def stamp_record(
    record: dict[str, Any],
    *,
    seq: int,
    prev_hash: str,
    key: bytes,
    ts: str | None = None,
) -> dict[str, Any]:
    """Stamp a record with monotonic seq, prev_hash, hash, and HMAC sig."""
    body = scrub_secrets(dict(record))
    body["seq"] = seq
    body["prev_hash"] = prev_hash
    body["ts"] = ts or datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    digest = compute_record_digest(body)
    body["hash"] = digest
    body["sig"] = sign_digest(digest, key)
    return body


def _tail_record(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    with path.open("rb") as handle:
        handle.seek(0, os.SEEK_END)
        size = handle.tell()
        if size == 0:
            return None
        window = 8_192
        while True:
            take = min(size, window)
            handle.seek(size - take)
            blob = handle.read(take)
            lines = blob.splitlines()
            if take < size and lines:
                lines = lines[1:]
            for raw in reversed(lines):
                if not raw.strip():
                    continue
                try:
                    record = json.loads(raw.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError):
                    continue
                if isinstance(record, dict) and "seq" in record and "hash" in record:
                    return record
            if take == size:
                return None
            window = min(size, window * 4)


def _acquire_file_lock(path: Path) -> int:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_CREAT | os.O_RDWR)
    if os.lseek(fd, 0, os.SEEK_END) == 0:
        os.write(fd, b"\0")
    os.lseek(fd, 0, os.SEEK_SET)
    if sys.platform == "win32":
        import msvcrt

        msvcrt.locking(fd, msvcrt.LK_LOCK, 1)
    else:
        import fcntl

        fcntl.flock(fd, fcntl.LOCK_EX)
    return fd


def _release_file_lock(fd: int) -> None:
    if sys.platform == "win32":
        import msvcrt

        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
    else:
        import fcntl

        fcntl.flock(fd, fcntl.LOCK_UN)
    os.close(fd)


class SignedAuditLog:
    """Cross-process-locked JSONL audit log with HMAC chain and head anchor."""

    def __init__(self, path: str | Path, key: bytes | None = None) -> None:
        self.path = Path(path)
        self.head_path = Path(str(self.path) + ".head")
        self.lock_path = Path(str(self.path) + ".lock")
        self.key = key if key is not None else derive_audit_key()
        self._lock = threading.Lock()
        self.path.parent.mkdir(parents=True, exist_ok=True)

    def append(self, record: dict[str, Any]) -> dict[str, Any]:
        """Hash, sign, fsync-append, and update the head anchor."""
        with self._lock:
            fd = _acquire_file_lock(self.lock_path)
            try:
                last = _tail_record(self.path)
                seq = 0 if last is None else int(last["seq"]) + 1
                prev = GENESIS if last is None else str(last["hash"])
                stamped = stamp_record(record, seq=seq, prev_hash=prev, key=self.key)
                line = json.dumps(
                    stamped, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str
                )
                with self.path.open("a", encoding="utf-8") as handle:
                    handle.write(line + "\n")
                    handle.flush()
                    os.fsync(handle.fileno())
                head = {
                    "seq": stamped["seq"],
                    "hash": stamped["hash"],
                    "sig": sign_digest(f"{stamped['seq']}.{stamped['hash']}", self.key),
                }
                tmp = self.head_path.with_suffix(self.head_path.suffix + ".tmp")
                tmp.write_text(json.dumps(head, sort_keys=True), encoding="utf-8")
                os.replace(tmp, self.head_path)
                return stamped
            finally:
                _release_file_lock(fd)


def verify_audit_log(path: str | Path, key: bytes | None = None) -> tuple[bool, str]:
    """Verify hash chain, HMAC signatures, and head anchor against tail truncation."""
    log_path = Path(path)
    verify_key = key if key is not None else derive_audit_key()
    if not log_path.is_file():
        return False, f"log not found: {log_path}"
    lines = [line for line in log_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    if not lines:
        return True, "intact: 0 records"

    prev = GENESIS
    last: dict[str, Any] | None = None
    for index, line in enumerate(lines):
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            return False, f"line {index + 1}: not valid JSON"
        if not isinstance(record, dict):
            return False, f"line {index + 1}: record is not an object"
        where = f"seq={record.get('seq')} line={index + 1}"
        if record.get("seq") != index:
            return False, f"{where}: sequence is {record.get('seq')}, expected {index}"
        if record.get("prev_hash") != prev:
            return False, f"{where}: prev_hash mismatch (reorder, insert, or delete)"
        digest = compute_record_digest(record)
        if record.get("hash") != digest:
            return False, f"{where}: hash mismatch (record modified)"
        expected_sig = sign_digest(digest, verify_key)
        if not hmac.compare_digest(str(record.get("sig", "")), expected_sig):
            return False, f"{where}: signature mismatch"
        prev = digest
        last = record

    head_path = Path(str(log_path) + ".head")
    if last is None:
        return True, "intact: 0 records"
    if not head_path.is_file():
        return True, f"intact: {len(lines)} records (no head anchor)"
    try:
        head = json.loads(head_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return False, "head anchor is not valid JSON"
    expected_head = sign_digest(f"{head.get('seq')}.{head.get('hash')}", verify_key)
    if not hmac.compare_digest(str(head.get("sig", "")), expected_head):
        return False, "head anchor signature mismatch"
    if head.get("seq") != last["seq"] or head.get("hash") != last["hash"]:
        return (
            False,
            f"truncation: head is at seq {head.get('seq')} but log ends at seq {last['seq']}",
        )
    return True, f"intact: {len(lines)} records, head seq {last['seq']}"


def render_audit_view(path: str | Path) -> str:
    """Format an audit JSONL log into a PM-readable chronological view."""
    log_path = Path(path)
    if not log_path.is_file():
        return "(no audit log)"
    blocks: list[str] = []
    for line in log_path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        record = json.loads(line)
        blocks.append(
            "\n".join(
                [
                    f"#{record.get('seq')} [day {record.get('sim_day', '?')}] "
                    f"{record.get('kind', record.get('event_type', 'action'))} -> "
                    f"{record.get('decision', record.get('status', '-'))} "
                    f"({record.get('specialist', 'engine')})",
                    f"  reason: {record.get('reason', '-')}",
                    f"  model: {record.get('model', '-')}  cost: ${float(record.get('cost_usd') or 0.0):.4f}  "
                    f"latency: {record.get('latency_ms', 0)}ms",
                ]
            )
        )
    return "\n\n".join(blocks) if blocks else "(empty log)"


def export_ecs(path: str | Path) -> list[dict[str, Any]]:
    """Export audit records in Elastic Common Schema (ECS)-compatible JSON."""
    log_path = Path(path)
    if not log_path.is_file():
        return []
    out: list[dict[str, Any]] = []
    for line in log_path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        rec = json.loads(line)
        decision = str(rec.get("decision", ""))
        outcome = "success" if decision in ("ALLOW", "MONITOR", "approved") else "failure" if decision in ("BLOCK", "rejected", "refused") else "unknown"
        out.append(
            {
                "@timestamp": rec.get("ts"),
                "event.kind": "event",
                "event.action": rec.get("kind") or rec.get("tool"),
                "event.outcome": outcome,
                "event.reason": rec.get("reason"),
                "kaya.job_id": rec.get("job_id"),
                "kaya.seq": rec.get("seq"),
                "kaya.specialist": rec.get("specialist"),
                "kaya.model": rec.get("model"),
                "kaya.cost_usd": rec.get("cost_usd", 0.0),
                "kaya.hash": rec.get("hash"),
            }
        )
    return out
