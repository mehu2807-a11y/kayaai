"""
Deterministic projections rebuilt by replaying events.

Projections are derived views of state computed from the event log.
Each projection stores a checksum; mismatches trigger rebuild.
"""

from __future__ import annotations

import json
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any, Optional

from engine.events import Event, EventStore, compute_checksum, deterministic_json_dumps


@dataclass
class ProjectionState:
    """Base class for projection state."""

    version: int = 0


class Projection(ABC):
    """Abstract base class for projections."""

    def __init__(self, name: str, job_id: str, event_store: EventStore):
        self.name = name
        self.job_id = job_id
        self.event_store = event_store
        self._state: Optional[ProjectionState] = None
        self._last_seq: int = 0

    @abstractmethod
    def initial_state(self) -> ProjectionState:
        """Return the initial state before any events."""

    @abstractmethod
    def apply_event(self, state: ProjectionState, event: Event) -> ProjectionState:
        """Apply a single event to the state. Returns new state."""

    def rebuild(self) -> ProjectionState:
        """Rebuild projection by replaying all events."""
        state = self.initial_state()
        events = self.event_store.get_all_events(self.job_id)
        for event in events:
            self._apply_event_inplace(state, event)
            self._last_seq = event.seq
        self._state = state
        return state

    def rebuild_incremental(self) -> ProjectionState:
        """Rebuild incrementally from last known position."""
        if self._state is None:
            return self.rebuild()
        events = self.event_store.get_events(self.job_id, after_seq=self._last_seq)
        if not events:
            return self._state
        state = self._clone_state(self._state)
        for event in events:
            self._apply_event_inplace(state, event)
            self._last_seq = event.seq
        self._state = state
        return state

    def _clone_state(self, state: ProjectionState) -> ProjectionState:
        """Shallow-clone state containers before applying incremental updates."""
        return state

    def _apply_event_inplace(self, state: ProjectionState, event: Event) -> None:
        """Mutate state in place (override for zero-copy rebuilds)."""
        new_state = self.apply_event(state, event)
        if new_state is not state:
            self._state = new_state

    @property
    def state(self) -> ProjectionState:
        if self._state is None:
            return self.rebuild()
        return self._state

    def compute_checksum(self) -> str:
        state_dict = self._state_to_dict(self.state)
        serialized = deterministic_json_dumps(state_dict)
        return compute_checksum(serialized)

    @abstractmethod
    def _state_to_dict(self, state: ProjectionState) -> dict[str, Any]:
        """Convert state to dictionary for serialization."""

    def verify_checksum(self) -> bool:
        stored = self.event_store.get_projection_checksum(self.name, self.job_id)
        if stored is None:
            return False
        computed = self.compute_checksum()
        return stored == computed

    def save_checksum(self) -> str:
        checksum = self.compute_checksum()
        self.event_store.save_projection_checksum(self.name, self.job_id, checksum)
        return checksum

    def verify_and_rebuild_if_needed(self) -> bool:
        if self.verify_checksum():
            return False
        self.rebuild()
        self.save_checksum()
        return True


@dataclass
class JobProjectionState(ProjectionState):
    """State of a single job."""

    job_id: str = ""
    job_text: str = ""
    job_type: str = "expedite_procurement"
    status: str = "pending"
    items: dict[str, dict[str, Any]] = field(default_factory=dict)
    schedule: dict[str, Any] = field(default_factory=dict)
    escalations: list[dict[str, Any]] = field(default_factory=list)
    security_taint: dict[str, Any] = field(default_factory=dict)
    current_day: int = 0
    created_at: int = 0


class JobProjection(Projection):
    """Projection of a single job's state."""

    def __init__(self, name: str, job_id: str, event_store: EventStore):
        super().__init__(name, job_id, event_store)
        self._commitment_ts: dict[str, int] = {}

    def initial_state(self) -> JobProjectionState:
        self._commitment_ts.clear()
        return JobProjectionState(job_id=self.job_id)

    def _clone_state(self, state: ProjectionState) -> JobProjectionState:
        assert isinstance(state, JobProjectionState)
        return JobProjectionState(
            version=state.version,
            job_id=state.job_id,
            job_text=state.job_text,
            job_type=state.job_type,
            status=state.status,
            items={k: dict(v) for k, v in state.items.items()},
            schedule=dict(state.schedule),
            escalations=list(state.escalations),
            security_taint=dict(state.security_taint),
            current_day=state.current_day,
            created_at=state.created_at,
        )

    def apply_event(self, state: ProjectionState, event: Event) -> JobProjectionState:
        next_state = self._clone_state(state)
        self._apply_event_inplace(next_state, event)
        return next_state

    def _apply_event_inplace(self, state: ProjectionState, event: Event) -> None:
        assert isinstance(state, JobProjectionState)
        state.version += 1

        if event.type == "job_created":
            payload = json.loads(event.payload_json)
            state.job_text = payload.get("job_text", "")
            state.job_type = payload.get("job_type", "expedite_procurement")
            state.status = "created"
            state.created_at = event.ts_sim

        elif event.type == "job_started":
            state.status = "running"

        elif event.type == "job_completed":
            state.status = "completed"

        elif event.type == "job_failed":
            state.status = "failed"

        elif event.type == "clock_advanced":
            payload = json.loads(event.payload_json)
            state.current_day += int(payload.get("days", 0))

        elif event.type == "clock_set":
            payload = json.loads(event.payload_json)
            state.current_day = int(payload.get("day", 0))

        elif event.type == "item_added":
            payload = json.loads(event.payload_json)
            item_id = payload.get("item_id")
            if item_id:
                state.items[item_id] = {
                    "item_id": item_id,
                    "item_type": payload.get("item_type"),
                    "vendor": payload.get("vendor"),
                    "vendor_id": payload.get("vendor_id"),
                    "vendor_email": payload.get("vendor_email"),
                    "activity_id": payload.get("activity_id"),
                    "due_day": payload.get("due_day"),
                    "status": "pending",
                    "chase_count": 0,
                    "unanswered_chases": 0,
                    "last_chase_day": None,
                    "last_reply_day": None,
                    "current_committed_day": None,
                    "risk_score": None,
                }

        elif event.type == "item_status_changed":
            payload = json.loads(event.payload_json)
            item_id = payload.get("item_id")
            if item_id and item_id in state.items:
                state.items[item_id]["status"] = payload.get("new_status")

        elif event.type == "chase_sent":
            payload = json.loads(event.payload_json)
            item_id = payload.get("item_id")
            if item_id and item_id in state.items:
                item = state.items[item_id]
                item["chase_count"] = item.get("chase_count", 0) + 1
                item["unanswered_chases"] = item.get("unanswered_chases", 0) + 1
                item["last_chase_day"] = event.ts_sim // 24

        elif event.type == "vendor_reply_received":
            payload = json.loads(event.payload_json)
            item_id = payload.get("item_id")
            if item_id and item_id in state.items:
                item = state.items[item_id]
                reply_day = event.ts_sim // 24
                current_reply_day = item.get("last_reply_day")
                if current_reply_day is None or reply_day > current_reply_day:
                    item["last_reply_day"] = reply_day
                verification = payload.get("verification")
                if verification is None or verification.get("verified", True):
                    item["unanswered_chases"] = 0

        elif event.type == "commitment_changed":
            payload = json.loads(event.payload_json)
            item_id = payload.get("item_id")
            if item_id and item_id in state.items:
                prev_ts = self._commitment_ts.get(item_id, -1)
                if event.ts_sim >= prev_ts:
                    state.items[item_id]["current_committed_day"] = payload.get("committed_day")
                    self._commitment_ts[item_id] = event.ts_sim

        elif event.type == "escalation_created":
            payload = json.loads(event.payload_json)
            state.escalations.append(
                {
                    "item_id": payload.get("item_id"),
                    "reason": payload.get("reason"),
                    "day": event.ts_sim // 24,
                }
            )

        elif event.type == "risk_scores_updated":
            payload = json.loads(event.payload_json)
            for iid, rscore in (payload.get("scores") or {}).items():
                if iid in state.items:
                    state.items[iid]["risk_score"] = rscore

        elif event.type == "security_taint_updated":
            state.security_taint = json.loads(event.payload_json)

    def _state_to_dict(self, state: ProjectionState) -> dict[str, Any]:
        assert isinstance(state, JobProjectionState)
        return {
            "job_id": state.job_id,
            "job_text": state.job_text,
            "job_type": state.job_type,
            "status": state.status,
            "items": state.items,
            "schedule": state.schedule,
            "escalations": state.escalations,
            "security_taint": state.security_taint,
            "current_day": state.current_day,
            "created_at": state.created_at,
            "version": state.version,
        }


@dataclass
class OutboxProjectionState(ProjectionState):
    """State of outbox actions."""

    pending_intents: dict[str, dict[str, Any]] = field(default_factory=dict)
    completed_actions: dict[str, dict[str, Any]] = field(default_factory=dict)
    failed_actions: dict[str, dict[str, Any]] = field(default_factory=dict)


class OutboxProjection(Projection):
    """Projection of outbox action state."""

    def initial_state(self) -> OutboxProjectionState:
        return OutboxProjectionState()

    def _clone_state(self, state: ProjectionState) -> OutboxProjectionState:
        assert isinstance(state, OutboxProjectionState)
        return OutboxProjectionState(
            version=state.version,
            pending_intents={k: dict(v) for k, v in state.pending_intents.items()},
            completed_actions={k: dict(v) for k, v in state.completed_actions.items()},
            failed_actions={k: dict(v) for k, v in state.failed_actions.items()},
        )

    def apply_event(self, state: ProjectionState, event: Event) -> OutboxProjectionState:
        next_state = self._clone_state(state)
        self._apply_event_inplace(next_state, event)
        return next_state

    def _apply_event_inplace(self, state: ProjectionState, event: Event) -> None:
        assert isinstance(state, OutboxProjectionState)
        state.version += 1

        if event.type == "outbox_intent":
            payload = json.loads(event.payload_json)
            idem_key = payload.get("idem_key")
            state.pending_intents[idem_key] = {
                "idem_key": idem_key,
                "action_type": payload.get("action_type"),
                "target": payload.get("target"),
                "payload": payload.get("payload"),
                "ts_sim": event.ts_sim,
            }

        elif event.type == "outbox_result":
            payload = json.loads(event.payload_json)
            idem_key = payload.get("idem_key")
            state.pending_intents.pop(idem_key, None)
            if payload.get("success"):
                state.completed_actions[idem_key] = {
                    "idem_key": idem_key,
                    "action_type": payload.get("action_type"),
                    "result_payload": payload.get("result_payload"),
                    "ts_sim": event.ts_sim,
                }
            else:
                state.failed_actions[idem_key] = {
                    "idem_key": idem_key,
                    "action_type": payload.get("action_type"),
                    "error": payload.get("error"),
                    "ts_sim": event.ts_sim,
                }

    def _state_to_dict(self, state: ProjectionState) -> dict[str, Any]:
        assert isinstance(state, OutboxProjectionState)
        return {
            "pending_intents": state.pending_intents,
            "completed_actions": state.completed_actions,
            "failed_actions": state.failed_actions,
            "version": state.version,
        }
