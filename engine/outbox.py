"""
Idempotent outbox for external actions.

Every external action (send_email, place_order) passes through the outbox:
1. Enforce optional ApprovalGate and declarative PolicyStore checks
2. Generate stable idempotency key (derived from approval_id when present)
3. Append outbox_intent event
4. Check if key already has a result
5. If result exists, return it without re-executing
6. Otherwise, execute against MockServer
7. Append outbox_result event idempotently
"""

from __future__ import annotations

import hashlib
import json
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Optional

from engine.events import Event, EventStore, make_idem_key

if TYPE_CHECKING:
    from engine.approval import ApprovalGate
    from engine.policy_bundle import PolicyStore
    from engine.security import SessionSecurityState


@dataclass(frozen=True)
class OutboxIntent:
    """Intent to perform an external action."""

    idem_key: str
    job_id: str
    action_type: str  # "send_email", "place_order"
    target: str  # recipient email or order identifier
    payload: dict[str, Any]
    intent_version: int
    ts_sim: int
    approval_id: Optional[str] = None


@dataclass(frozen=True)
class OutboxResult:
    """Result of an external action."""

    idem_key: str
    job_id: str
    action_type: str
    success: bool
    result_payload: dict[str, Any]
    error: Optional[str] = None
    ts_sim: int = 0


class MockServer(ABC):
    """Abstract interface for mock external servers."""

    @abstractmethod
    def execute(self, idem_key: str, action_type: str, payload: dict[str, Any]) -> dict[str, Any]:
        """Execute an action. Returns result payload."""

    @abstractmethod
    def check_idempotency(self, idem_key: str) -> Optional[dict[str, Any]]:
        """Check if an idempotency key has already been processed. Returns result if exists."""


def _make_approval_idem_key(job_id: str, action_type: str, target: str, approval_id: str) -> str:
    raw = f"{job_id}|{action_type}|{target}|approval|{approval_id}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]


class Outbox:
    """
    Manages the idempotent outbox pattern with defense-in-depth approval & policy checks.

    Guarantees that a logical external action is performed no more than once and never
    executes unapproved irreversible actions when wired with an ApprovalGate.
    """

    def __init__(
        self,
        event_store: EventStore,
        mock_server: MockServer,
        approval_gate: Optional[ApprovalGate] = None,
        policy_store: Optional[PolicyStore] = None,
        security_state: Optional[SessionSecurityState] = None,
    ):
        self.event_store = event_store
        self.mock_server = mock_server
        self.approval_gate = approval_gate
        self.policy_store = policy_store
        self.security_state = security_state

    def _get_next_intent_version(self, job_id: str, action_type: str, target: str) -> int:
        """Get the next intent version for a given action."""
        events = self.event_store.get_all_events(job_id)
        max_version = 0
        for event in events:
            if event.type == "outbox_intent":
                payload = json.loads(event.payload_json)
                if payload.get("action_type") == action_type and payload.get("target") == target:
                    max_version = max(max_version, int(payload.get("intent_version", 0)))
        return max_version + 1

    def _check_gates(
        self,
        job_id: str,
        action_type: str,
        target: str,
        payload: dict[str, Any],
        approval_id: Optional[str],
        ts_sim: int = 0,
    ) -> Optional[str]:
        """Return an error reason if approval, policy, or security taint prevents execution."""
        decided_by_human = False
        if self.approval_gate is not None and self.approval_gate.require_approval(action_type):
            if not approval_id:
                return f"Approval required for irreversible action '{action_type}'"
            can_exec, reason = self.approval_gate.can_execute(approval_id, job_id)
            if not can_exec:
                return f"Approval gate blocked execution: {reason}"
            record = self.approval_gate.check_approval(approval_id, job_id)
            decided_by_human = bool(record and record.decided_by and record.decided_by != "auto-approve-test")

        if self.policy_store is not None:
            allowed, policy_reason = self.policy_store.validate_action(action_type, target, payload)
            if not allowed:
                return f"Policy gate blocked execution: {policy_reason}"

        if self.security_state is not None:
            rate_hits = self.security_state.observe_sim_action(action_type, "egress", ts_sim // 24)
            if rate_hits:
                return f"Abuse gate blocked execution: {rate_hits[0]}"
            taint_hits = self.security_state.check_egress_taint(json.dumps(payload, default=str))
            if taint_hits:
                # Hard-block leaked secrets/IBANs; confused-deputy requires explicit human sign-off (never auto-approve)
                if any("tainted secret" in h or "tainted bank" in h for h in taint_hits):
                    return f"DLP taint blocked execution: {taint_hits[0]}"
                if not decided_by_human:
                    return f"Confused-deputy STEP_UP required: {taint_hits[0]}"
        return None

    def enqueue_action(
        self,
        job_id: str,
        action_type: str,
        target: str,
        payload: dict[str, Any],
        ts_sim: int,
        approval_id: Optional[str] = None,
    ) -> OutboxIntent:
        """
        Enqueue an external action for execution.

        Uses approval_id to keep idempotency keys stable across retries of the same approval.
        """
        if approval_id:
            # Reuse existing intent if this approval was already enqueued
            for event in self.event_store.get_all_events(job_id):
                if event.type == "outbox_intent":
                    existing = json.loads(event.payload_json)
                    if (
                        existing.get("approval_id") == approval_id
                        and existing.get("action_type") == action_type
                    ):
                        return OutboxIntent(
                            idem_key=existing["idem_key"],
                            job_id=job_id,
                            action_type=action_type,
                            target=existing.get("target", target),
                            payload=existing.get("payload", payload),
                            intent_version=int(existing.get("intent_version", 1)),
                            ts_sim=event.ts_sim,
                            approval_id=approval_id,
                        )
            intent_version = self._get_next_intent_version(job_id, action_type, target)
            idem_key = _make_approval_idem_key(job_id, action_type, target, approval_id)
        else:
            intent_version = self._get_next_intent_version(job_id, action_type, target)
            idem_key = make_idem_key(job_id, action_type, target, intent_version)

        intent = OutboxIntent(
            idem_key=idem_key,
            job_id=job_id,
            action_type=action_type,
            target=target,
            payload=payload,
            intent_version=intent_version,
            ts_sim=ts_sim,
            approval_id=approval_id,
        )

        event = Event(
            seq=0,
            ts_sim=ts_sim,
            job_id=job_id,
            type="outbox_intent",
            payload_json=json.dumps(
                {
                    "idem_key": idem_key,
                    "action_type": action_type,
                    "target": target,
                    "payload": payload,
                    "intent_version": intent_version,
                    "approval_id": approval_id,
                },
                sort_keys=True,
            ),
            idem_key=idem_key,
        )
        self.event_store.append(event)
        return intent

    def execute_intent(self, intent: OutboxIntent) -> OutboxResult:
        """
        Execute an outbox intent, enforcing approval/policy gates and idempotency.
        """
        gate_error = self._check_gates(
            intent.job_id,
            intent.action_type,
            intent.target,
            intent.payload,
            intent.approval_id,
            ts_sim=intent.ts_sim,
        )
        if gate_error is not None:
            result = OutboxResult(
                idem_key=intent.idem_key,
                job_id=intent.job_id,
                action_type=intent.action_type,
                success=False,
                result_payload={},
                error=gate_error,
                ts_sim=intent.ts_sim,
            )
            self._append_result_once(result)
            return result

        existing_result = self.mock_server.check_idempotency(intent.idem_key)
        if existing_result is not None:
            result = OutboxResult(
                idem_key=intent.idem_key,
                job_id=intent.job_id,
                action_type=intent.action_type,
                success=existing_result.get("success", False),
                result_payload=existing_result.get("result_payload", {}),
                error=existing_result.get("error"),
                ts_sim=intent.ts_sim,
            )
        else:
            exec_payload = dict(intent.payload)
            exec_payload.setdefault("job_id", intent.job_id)
            exec_payload.setdefault("recipient", intent.target)
            exec_payload.setdefault("target", intent.target)
            exec_payload.setdefault("ts_sim", intent.ts_sim)
            try:
                result_payload = self.mock_server.execute(
                    intent.idem_key, intent.action_type, exec_payload
                )
                result = OutboxResult(
                    idem_key=intent.idem_key,
                    job_id=intent.job_id,
                    action_type=intent.action_type,
                    success=True,
                    result_payload=result_payload,
                    ts_sim=intent.ts_sim,
                )
            except Exception as exc:
                result = OutboxResult(
                    idem_key=intent.idem_key,
                    job_id=intent.job_id,
                    action_type=intent.action_type,
                    success=False,
                    result_payload={},
                    error=str(exc),
                    ts_sim=intent.ts_sim,
                )

        self._append_result_once(result)
        return result

    def _append_result_once(self, result: OutboxResult, *, recovered: bool = False) -> None:
        payload_dict: dict[str, Any] = {
            "idem_key": result.idem_key,
            "action_type": result.action_type,
            "success": result.success,
            "result_payload": result.result_payload,
            "error": result.error,
        }
        if recovered:
            payload_dict["recovered"] = True
        # Only deduplicate successful outbox_result rows by idem_key so transient failures don't block retries
        event = Event(
            seq=0,
            ts_sim=result.ts_sim,
            job_id=result.job_id,
            type="outbox_result",
            payload_json=json.dumps(payload_dict, sort_keys=True),
            idem_key=result.idem_key if result.success else None,
        )
        self.event_store.append(event)

    def execute_action(
        self,
        job_id: str,
        action_type: str,
        target: str,
        payload: dict[str, Any],
        ts_sim: int,
        approval_id: Optional[str] = None,
    ) -> OutboxResult:
        """Convenience method: enqueue and execute in one call."""
        intent = self.enqueue_action(job_id, action_type, target, payload, ts_sim, approval_id)
        return self.execute_intent(intent)

    def reconcile_on_startup(self, job_id: str) -> list[OutboxResult]:
        """
        Reconcile pending intents on startup.

        Finds all intent events without corresponding results, queries mock server,
        and recovers or retries approved intents.
        """
        events = self.event_store.get_all_events(job_id)
        intents: dict[str, OutboxIntent] = {}
        results: dict[str, OutboxResult] = {}

        for event in events:
            if event.type == "outbox_intent":
                payload = json.loads(event.payload_json)
                intent = OutboxIntent(
                    idem_key=payload["idem_key"],
                    job_id=event.job_id,
                    action_type=payload["action_type"],
                    target=payload["target"],
                    payload=payload["payload"],
                    intent_version=int(payload["intent_version"]),
                    ts_sim=event.ts_sim,
                    approval_id=payload.get("approval_id"),
                )
                intents[intent.idem_key] = intent
            elif event.type == "outbox_result":
                payload = json.loads(event.payload_json)
                result = OutboxResult(
                    idem_key=payload["idem_key"],
                    job_id=event.job_id,
                    action_type=payload["action_type"],
                    success=bool(payload["success"]),
                    result_payload=payload.get("result_payload", {}),
                    error=payload.get("error"),
                    ts_sim=event.ts_sim,
                )
                results[result.idem_key] = result

        reconciled_results: list[OutboxResult] = []
        for idem_key, intent in intents.items():
            if idem_key not in results:
                existing = self.mock_server.check_idempotency(idem_key)
                if existing is not None:
                    recovered_result = OutboxResult(
                        idem_key=idem_key,
                        job_id=intent.job_id,
                        action_type=intent.action_type,
                        success=existing.get("success", False),
                        result_payload=existing.get("result_payload", {}),
                        error=existing.get("error"),
                        ts_sim=intent.ts_sim,
                    )
                    self._append_result_once(recovered_result, recovered=True)
                    reconciled_results.append(recovered_result)
                else:
                    result = self.execute_intent(intent)
                    reconciled_results.append(result)

        return reconciled_results
