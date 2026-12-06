"""
Idempotent outbox for external actions.

Every external action (send_email, place_order) passes through the outbox:
1. Generate idempotency key
2. Append intent event
3. Check if key already has a result
4. If result exists, return it without re-executing
5. Otherwise, perform action against mock server
6. Append result event
7. Update projection via replay or deterministic handling
"""

from __future__ import annotations

import json
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Any, Optional

from engine.events import Event, EventStore, make_idem_key
from engine.envelope import MCPResponse, make_deterministic_response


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
        pass

    @abstractmethod
    def check_idempotency(self, idem_key: str) -> Optional[dict[str, Any]]:
        """Check if an idempotency key has already been processed. Returns result if exists."""
        pass


class Outbox:
    """
    Manages the idempotent outbox pattern.

    Guarantees that a logical external action is performed no more than once.
    """

    def __init__(self, event_store: EventStore, mock_server: MockServer):
        self.event_store = event_store
        self.mock_server = mock_server

    def _get_next_intent_version(self, job_id: str, action_type: str, target: str) -> int:
        """Get the next intent version for a given action."""
        events = self.event_store.get_all_events(job_id)
        max_version = 0
        for event in events:
            if event.type == "outbox_intent":
                import json
                payload = json.loads(event.payload_json)
                if payload.get("action_type") == action_type and payload.get("target") == target:
                    max_version = max(max_version, payload.get("intent_version", 0))
        return max_version + 1

    def enqueue_action(
        self,
        job_id: str,
        action_type: str,
        target: str,
        payload: dict[str, Any],
        ts_sim: int,
        approval_id: Optional[str] = None
    ) -> OutboxIntent:
        """
        Enqueue an external action for execution.

        Creates an idempotency key and appends an intent event.
        """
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
            approval_id=approval_id
        )

        # Append intent event
        import json
        event = Event(
            seq=0,
            ts_sim=ts_sim,
            job_id=job_id,
            type="outbox_intent",
            payload_json=json.dumps({
                "idem_key": idem_key,
                "action_type": action_type,
                "target": target,
                "payload": payload,
                "intent_version": intent_version,
                "approval_id": approval_id
            }, sort_keys=True),
            idem_key=idem_key
        )
        self.event_store.append(event)

        return intent

    def execute_intent(self, intent: OutboxIntent) -> OutboxResult:
        """
        Execute an outbox intent, respecting idempotency.

        Checks mock server for existing result before executing.
        """
        # Check if already processed
        existing_result = self.mock_server.check_idempotency(intent.idem_key)
        if existing_result is not None:
            # Already executed - return cached result
            result = OutboxResult(
                idem_key=intent.idem_key,
                job_id=intent.job_id,
                action_type=intent.action_type,
                success=existing_result.get("success", False),
                result_payload=existing_result.get("result_payload", {}),
                error=existing_result.get("error"),
                ts_sim=intent.ts_sim
            )
        else:
            # Execute the action
            try:
                result_payload = self.mock_server.execute(intent.idem_key, intent.action_type, intent.payload)
                result = OutboxResult(
                    idem_key=intent.idem_key,
                    job_id=intent.job_id,
                    action_type=intent.action_type,
                    success=True,
                    result_payload=result_payload,
                    ts_sim=intent.ts_sim
                )
            except Exception as e:
                result = OutboxResult(
                    idem_key=intent.idem_key,
                    job_id=intent.job_id,
                    action_type=intent.action_type,
                    success=False,
                    result_payload={},
                    error=str(e),
                    ts_sim=intent.ts_sim
                )

        # Append result event
        import json
        event = Event(
            seq=0,
            ts_sim=result.ts_sim,
            job_id=result.job_id,
            type="outbox_result",
            payload_json=json.dumps({
                "idem_key": result.idem_key,
                "action_type": result.action_type,
                "success": result.success,
                "result_payload": result.result_payload,
                "error": result.error
            }, sort_keys=True),
            idem_key=result.idem_key
        )
        self.event_store.append(event)

        return result

    def execute_action(
        self,
        job_id: str,
        action_type: str,
        target: str,
        payload: dict[str, Any],
        ts_sim: int,
        approval_id: Optional[str] = None
    ) -> OutboxResult:
        """
        Convenience method: enqueue and execute in one call.

        Returns the result of the action.
        """
        intent = self.enqueue_action(job_id, action_type, target, payload, ts_sim, approval_id)
        return self.execute_intent(intent)

    def reconcile_on_startup(self, job_id: str) -> list[OutboxResult]:
        """
        Reconcile pending intents on startup.

        Finds all intent events without corresponding results,
        queries mock server, and recovers or retries as needed.
        """
        events = self.event_store.get_all_events(job_id)

        # Find all intents
        intents: dict[str, OutboxIntent] = {}
        results: dict[str, OutboxResult] = {}

        for event in events:
            if event.type == "outbox_intent":
                import json
                payload = json.loads(event.payload_json)
                intent = OutboxIntent(
                    idem_key=payload["idem_key"],
                    job_id=event.job_id,
                    action_type=payload["action_type"],
                    target=payload["target"],
                    payload=payload["payload"],
                    intent_version=payload["intent_version"],
                    ts_sim=event.ts_sim,
                    approval_id=payload.get("approval_id")
                )
                intents[intent.idem_key] = intent
            elif event.type == "outbox_result":
                import json
                payload = json.loads(event.payload_json)
                result = OutboxResult(
                    idem_key=payload["idem_key"],
                    job_id=event.job_id,
                    action_type=payload["action_type"],
                    success=payload["success"],
                    result_payload=payload["result_payload"],
                    error=payload.get("error"),
                    ts_sim=event.ts_sim
                )
                results[result.idem_key] = result

        # Reconcile: find intents without results
        reconciled_results = []
        for idem_key, intent in intents.items():
            if idem_key not in results:
                # No result event - check mock server
                existing = self.mock_server.check_idempotency(idem_key)
                if existing is not None:
                    # Mock server has result - append recovered result event
                    recovered_result = OutboxResult(
                        idem_key=idem_key,
                        job_id=intent.job_id,
                        action_type=intent.action_type,
                        success=existing.get("success", False),
                        result_payload=existing.get("result_payload", {}),
                        error=existing.get("error"),
                        ts_sim=intent.ts_sim
                    )
                    # Append recovered result event
                    import json
                    event = Event(
                        seq=0,
                        ts_sim=recovered_result.ts_sim,
                        job_id=recovered_result.job_id,
                        type="outbox_result",
                        payload_json=json.dumps({
                            "idem_key": recovered_result.idem_key,
                            "action_type": recovered_result.action_type,
                            "success": recovered_result.success,
                            "result_payload": recovered_result.result_payload,
                            "error": recovered_result.error,
                            "recovered": True
                        }, sort_keys=True),
                        idem_key=recovered_result.idem_key
                    )
                    self.event_store.append(event)
                    reconciled_results.append(recovered_result)
                else:
                    # Not executed - safe to retry
                    result = self.execute_intent(intent)
                    reconciled_results.append(result)

        return reconciled_results