"""
Deterministic chase policy and business logic.

The LLM must never hold application state or make policy decisions.
All business policy is deterministic Python code.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Optional

from engine.events import EventStore

# Chase policy default constants
LATENESS_THRESHOLD_DAYS = 7
CHASE_COOLDOWN_DAYS = 3
MAX_UNANSWERED_CHASES = 2


@dataclass(frozen=True)
class ItemState:
    """Current state of an item for policy decisions."""

    item_id: str
    item_type: str  # "submittal" or "purchase_order" or "rfi"
    vendor: str
    activity_id: str
    due_day: int
    status: str
    chase_count: int
    last_chase_day: Optional[int]
    last_reply_day: Optional[int]
    current_committed_day: Optional[int]
    vendor_id: Optional[str] = None
    unanswered_chases: Optional[int] = None

    @property
    def effective_unanswered_chases(self) -> int:
        if self.unanswered_chases is not None:
            return self.unanswered_chases
        return self.chase_count


@dataclass(frozen=True)
class ChaseDecision:
    """Result of chase policy evaluation."""

    should_chase: bool
    reason: str
    unanswered_chases: int
    days_late: int
    days_since_last_chase: Optional[int]


def get_all_item_states(
    event_store: EventStore,
    job_id: str,
    *,
    events: list[Any] | None = None,
) -> dict[str, ItemState]:
    """Reconstruct all item states for a job in one O(E) pass over the event log."""
    source_events = events if events is not None else event_store.get_all_events(job_id)
    records: dict[str, dict[str, Any]] = {}

    for event in source_events:
        if event.type not in (
            "item_added",
            "chase_sent",
            "vendor_reply_received",
            "commitment_changed",
            "item_status_changed",
        ):
            continue
        payload = json.loads(event.payload_json)
        item_id = payload.get("item_id")
        if not item_id:
            continue

        if event.type == "item_added":
            if item_id not in records:
                records[item_id] = {
                    "meta": payload,
                    "chase_count": 0,
                    "unanswered_chases": 0,
                    "last_chase_day": None,
                    "last_reply_day": None,
                    "current_committed_day": None,
                    "last_commitment_ts": -1,
                    "status": "pending",
                }
            continue

        rec = records.get(item_id)
        if rec is None:
            continue

        if event.type == "chase_sent":
            rec["chase_count"] += 1
            rec["unanswered_chases"] += 1
            rec["last_chase_day"] = event.ts_sim // 24

        elif event.type == "vendor_reply_received":
            reply_day = event.ts_sim // 24
            if rec["last_reply_day"] is None or reply_day > rec["last_reply_day"]:
                rec["last_reply_day"] = reply_day
            verification = payload.get("verification")
            if verification is None or verification.get("verified", True):
                rec["unanswered_chases"] = 0

        elif event.type == "commitment_changed":
            if event.ts_sim >= rec["last_commitment_ts"]:
                rec["current_committed_day"] = payload.get("committed_day")
                rec["last_commitment_ts"] = event.ts_sim

        elif event.type == "item_status_changed":
            rec["status"] = payload.get("new_status", rec["status"])

    return {
        item_id: ItemState(
            item_id=item_id,
            item_type=rec["meta"].get("item_type", ""),
            vendor=rec["meta"].get("vendor", ""),
            vendor_id=rec["meta"].get("vendor_id"),
            activity_id=rec["meta"].get("activity_id", ""),
            due_day=rec["meta"].get("due_day", 0),
            status=rec["status"],
            chase_count=rec["chase_count"],
            last_chase_day=rec["last_chase_day"],
            last_reply_day=rec["last_reply_day"],
            current_committed_day=rec["current_committed_day"],
            unanswered_chases=rec["unanswered_chases"],
        )
        for item_id, rec in records.items()
    }


def get_item_state(event_store: EventStore, job_id: str, item_id: str) -> Optional[ItemState]:
    """Reconstruct item state deterministically from event log."""
    return get_all_item_states(event_store, job_id).get(item_id)


def evaluate_chase_policy(
    item: ItemState,
    current_day: int,
    *,
    lateness_threshold_days: int = LATENESS_THRESHOLD_DAYS,
    submittal_lateness_threshold_days: Optional[int] = None,
    chase_cooldown_days: int = CHASE_COOLDOWN_DAYS,
    max_unanswered_chases: int = MAX_UNANSWERED_CHASES,
) -> ChaseDecision:
    """
    Evaluate deterministic chase policy for an item.

    Submittals can optionally use a separate lateness threshold from purchase orders.
    """
    threshold = (
        submittal_lateness_threshold_days
        if submittal_lateness_threshold_days is not None and item.item_type == "submittal"
        else lateness_threshold_days
    )
    committed_day = (
        item.current_committed_day if item.current_committed_day is not None else item.due_day
    )
    days_late = current_day - committed_day
    unanswered = item.effective_unanswered_chases

    if days_late <= threshold:
        return ChaseDecision(
            should_chase=False,
            reason=f"Item not late enough: {days_late} days late (threshold: {threshold})",
            unanswered_chases=unanswered,
            days_late=days_late,
            days_since_last_chase=None,
        )

    if item.last_chase_day is not None:
        days_since_last_chase = current_day - item.last_chase_day
        if days_since_last_chase < chase_cooldown_days:
            return ChaseDecision(
                should_chase=False,
                reason=f"Chase cooldown active: {days_since_last_chase} days since last chase (cooldown: {chase_cooldown_days})",
                unanswered_chases=unanswered,
                days_late=days_late,
                days_since_last_chase=days_since_last_chase,
            )
    else:
        days_since_last_chase = None

    if unanswered >= max_unanswered_chases:
        return ChaseDecision(
            should_chase=False,
            reason=f"Max unanswered chases reached ({max_unanswered_chases}) - escalation required",
            unanswered_chases=unanswered,
            days_late=days_late,
            days_since_last_chase=days_since_last_chase,
        )

    return ChaseDecision(
        should_chase=True,
        reason=f"Item is {days_late} days late, cooldown satisfied, {unanswered} previous unanswered chases",
        unanswered_chases=unanswered,
        days_late=days_late,
        days_since_last_chase=days_since_last_chase,
    )


def _collect_item_ids(event_store: EventStore, job_id: str) -> list[str]:
    events = event_store.get_all_events(job_id)
    seen: set[str] = set()
    ordered: list[str] = []
    for event in events:
        if event.type == "item_added":
            payload = json.loads(event.payload_json)
            item_id = payload.get("item_id")
            if item_id and item_id not in seen:
                seen.add(item_id)
                ordered.append(item_id)
    return ordered


def get_items_eligible_for_chase(
    event_store: EventStore,
    job_id: str,
    current_day: int,
    *,
    lateness_threshold_days: int = LATENESS_THRESHOLD_DAYS,
    submittal_lateness_threshold_days: Optional[int] = None,
    chase_cooldown_days: int = CHASE_COOLDOWN_DAYS,
    max_unanswered_chases: int = MAX_UNANSWERED_CHASES,
    events: list[Any] | None = None,
) -> list[tuple[ItemState, ChaseDecision]]:
    """Get all items eligible for chase on the current day."""
    eligible: list[tuple[ItemState, ChaseDecision]] = []
    for item_state in get_all_item_states(event_store, job_id, events=events).values():
        if item_state.status not in ("completed", "cancelled", "escalated"):
            decision = evaluate_chase_policy(
                item_state,
                current_day,
                lateness_threshold_days=lateness_threshold_days,
                submittal_lateness_threshold_days=submittal_lateness_threshold_days,
                chase_cooldown_days=chase_cooldown_days,
                max_unanswered_chases=max_unanswered_chases,
            )
            if decision.should_chase:
                eligible.append((item_state, decision))
    return eligible


def check_escalation_required(
    item: ItemState,
    *,
    max_unanswered_chases: int = MAX_UNANSWERED_CHASES,
) -> tuple[bool, str]:
    """Check if an item requires human escalation due to unanswered chases."""
    unanswered = item.effective_unanswered_chases
    if unanswered >= max_unanswered_chases:
        return True, f"Item has {unanswered} unanswered chases (max: {max_unanswered_chases})"
    return False, ""


def get_items_requiring_escalation(
    event_store: EventStore,
    job_id: str,
    *,
    max_unanswered_chases: int = MAX_UNANSWERED_CHASES,
    events: list[Any] | None = None,
) -> list[tuple[ItemState, str]]:
    """Find open, unescalated items that have reached max unanswered chases."""
    escalations: list[tuple[ItemState, str]] = []
    for item_state in get_all_item_states(event_store, job_id, events=events).values():
        if item_state.status not in ("completed", "cancelled", "escalated"):
            needs_esc, reason = check_escalation_required(
                item_state, max_unanswered_chases=max_unanswered_chases
            )
            if needs_esc:
                escalations.append((item_state, reason))
    return escalations


@dataclass(frozen=True)
class EscalationInfo:
    """Information about an escalation."""

    item_id: str
    item_type: str
    vendor: str
    activity_id: str
    days_late: int
    chase_count: int
    reason: str
