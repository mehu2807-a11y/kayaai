"""Declarative YAML policy bundle loader with atomic swap and validation."""

from __future__ import annotations

import hashlib
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from engine.security import extract_sensitive_tokens


class PolicyError(ValueError):
    """Raised when policy YAML files fail schema or regex validation."""


@dataclass(frozen=True)
class ActionPolicy:
    """Declarative constraints for an irreversible external action."""

    name: str
    effect: str  # "step_up", "allow", "block"
    require_approval: bool
    max_body_bytes: int = 16_384
    allow_domains: tuple[str, ...] = ()
    deny_recipient_patterns: tuple[re.Pattern[str], ...] = ()
    block_secrets_in_body: bool = True


@dataclass(frozen=True)
class PolicyBundle:
    """Validated policy snapshot."""

    version: str
    actions: dict[str, ActionPolicy] = field(default_factory=dict)
    max_actions_per_job: int = 500
    load_ms: float = 0.0


def default_policy_bundle() -> PolicyBundle:
    """Safe default policy when no YAML directory is present."""
    return PolicyBundle(
        version="builtin-default",
        actions={
            "send_email": ActionPolicy(
                name="send_email",
                effect="step_up",
                require_approval=True,
                max_body_bytes=16_384,
                allow_domains=("example", "example.com"),
                deny_recipient_patterns=(re.compile(r"\s"),),
                block_secrets_in_body=True,
            ),
            "place_order": ActionPolicy(
                name="place_order",
                effect="step_up",
                require_approval=True,
                max_body_bytes=16_384,
                block_secrets_in_body=True,
            ),
        },
        max_actions_per_job=500,
    )


def load_policy_bundle(directory: str | Path) -> PolicyBundle:
    """Parse and validate all YAML files in directory."""
    started = time.perf_counter()
    path = Path(directory)
    if not path.is_dir():
        raise PolicyError(f"policy directory not found: {path}")
    yaml_files = sorted(path.glob("*.yaml"))
    if not yaml_files:
        raise PolicyError(f"no policy YAML files found in {path}")

    digest = hashlib.sha256()
    merged_actions: dict[str, ActionPolicy] = {}
    max_actions = 500

    for yaml_path in yaml_files:
        raw_bytes = yaml_path.read_bytes()
        digest.update(yaml_path.name.encode("utf-8"))
        digest.update(raw_bytes)
        try:
            data = yaml.safe_load(raw_bytes.decode("utf-8"))
        except yaml.YAMLError as exc:
            raise PolicyError(f"{yaml_path.name}: {exc}") from exc
        if not isinstance(data, dict):
            raise PolicyError(f"{yaml_path.name}: expected YAML mapping")

        if "max_actions_per_job" in data:
            max_actions = int(data["max_actions_per_job"])
            if max_actions <= 0:
                raise PolicyError(f"{yaml_path.name}: max_actions_per_job must be positive")

        actions_raw = data.get("actions") or {}
        if not isinstance(actions_raw, dict):
            raise PolicyError(f"{yaml_path.name}: actions must be a mapping")
        for action_name, spec in actions_raw.items():
            if not isinstance(spec, dict):
                raise PolicyError(f"{yaml_path.name}.{action_name}: expected mapping")
            effect = str(spec.get("effect", "step_up"))
            if effect not in ("step_up", "allow", "block"):
                raise PolicyError(f"{yaml_path.name}.{action_name}: invalid effect {effect!r}")
            deny_patterns: list[re.Pattern[str]] = []
            for pat in spec.get("deny_recipient_patterns") or []:
                try:
                    deny_patterns.append(re.compile(str(pat), re.IGNORECASE))
                except re.error as exc:
                    raise PolicyError(f"{yaml_path.name}.{action_name}: bad regex {pat!r}: {exc}") from exc
            merged_actions[str(action_name)] = ActionPolicy(
                name=str(action_name),
                effect=effect,
                require_approval=bool(spec.get("require_approval", True)),
                max_body_bytes=int(spec.get("max_body_bytes", 16_384)),
                allow_domains=tuple(str(d).lower().lstrip(".") for d in (spec.get("allow_domains") or ())),
                deny_recipient_patterns=tuple(deny_patterns),
                block_secrets_in_body=bool(spec.get("block_secrets_in_body", True)),
            )

    elapsed_ms = round((time.perf_counter() - started) * 1000, 3)
    return PolicyBundle(
        version=digest.hexdigest()[:12],
        actions=merged_actions,
        max_actions_per_job=max_actions,
        load_ms=elapsed_ms,
    )


class PolicyStore:
    """Atomic hot-reloading policy store that detects adds, edits, and deletions."""

    def __init__(self, directory: str | Path) -> None:
        self.directory = Path(directory)
        self.bundle: PolicyBundle = default_policy_bundle()
        self.last_error: str = ""
        self._fingerprint: tuple[tuple[str, int, int], ...] | None = None
        self.boot_event = self.reload_if_changed()

    def fingerprint(self) -> tuple[tuple[str, int, int], ...] | None:
        if not self.directory.is_dir():
            return None
        entries = []
        for path in sorted(self.directory.glob("*.yaml")):
            stat = path.stat()
            entries.append((path.name, stat.st_mtime_ns, stat.st_size))
        return tuple(entries)

    def reload_if_changed(self) -> dict[str, Any] | None:
        current = self.fingerprint()
        if current == self._fingerprint:
            return None
        if current is None:
            self._fingerprint = None
            return None
        try:
            loaded = load_policy_bundle(self.directory)
        except PolicyError as exc:
            self.last_error = str(exc)
            self._fingerprint = current
            return {
                "kind": "policy_reload",
                "decision": "BLOCK",
                "reason": f"Rejected invalid policy YAML ({exc}); keeping {self.bundle.version}.",
                "policy_version": self.bundle.version,
            }
        self.bundle = loaded
        self.last_error = ""
        self._fingerprint = current
        return {
            "kind": "policy_reload",
            "decision": "ALLOW",
            "reason": f"Loaded policy bundle {loaded.version} in {loaded.load_ms:.2f}ms.",
            "policy_version": loaded.version,
            "latency_ms": loaded.load_ms,
        }

    def validate_action(self, action_type: str, target: str, payload: dict[str, Any]) -> tuple[bool, str]:
        """Validate outbound action target and payload against the active policy bundle."""
        self.reload_if_changed()
        rule = self.bundle.actions.get(action_type)
        if rule is None:
            return False, f"Action '{action_type}' is not allowed by policy {self.bundle.version}."
        if rule.effect == "block":
            return False, f"Action '{action_type}' is explicitly blocked by policy {self.bundle.version}."

        if action_type == "send_email":
            recipient = str(target or "").strip()
            if "@" not in recipient:
                return False, f"Invalid recipient email address: {recipient!r}"
            for pattern in rule.deny_recipient_patterns:
                if pattern.search(recipient):
                    return False, f"Recipient email matches denied pattern: {recipient!r}"
            if rule.allow_domains:
                domain = recipient.rsplit("@", 1)[1].lower().strip(".")
                if not any(domain == d or domain.endswith(f".{d}") for d in rule.allow_domains):
                    return False, f"Recipient domain '{domain}' is outside allowed vendor domains."

        serialized = str(payload)
        if len(serialized.encode("utf-8")) > rule.max_body_bytes:
            return False, f"Payload exceeds max_body_bytes ({rule.max_body_bytes})."

        if rule.block_secrets_in_body:
            dlp = extract_sensitive_tokens(serialized)
            if dlp.has_secrets:
                return False, "Outbound payload blocked: sensitive secret or bank identifier detected."

        return True, f"Policy {self.bundle.version} satisfied."
