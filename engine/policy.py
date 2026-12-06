"""
Deterministic chase policy and business logic.

The LLM must never hold application state or make policy decisions.
All business policy is deterministic Python code.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

from engine.events import Event, EventStore


# Chase policy constants
LATENESS_THRESHOLD_DAYS = 7
CHASE_COOLDOWN_DAYS = 3
MAX_UNANSWERED_CHASES = 2


@dataclass(frozen=True)
class ItemState:
    """Current state of an item for policy decisions."""
    item_id: str
    item_type: str  # "submittal" or "purchase_order"
    vendor: str
    activity_id: str
    due_day: int
    status: str
    chase_count: int
    last_chase_day: Optional[int]
    last_reply_day: Optional[int]
    current_committed_day: Optional[int]
    vendor_id: Optional[str] = None


@dataclass(frozen=True)
class ChaseDecision:
    """Result of chase policy evaluation."""
    should_chase: bool
    reason: str
    unanswered_chases: int
    days_late: int
    days_since_last_chase: Optional[int]


def get_item_state(event_store: EventStore, job_id: str, item_id: str) -> Optional[ItemState]:
    """Reconstruct item state from event log."""
    events = event_store.get_all_events(job_id)

    item_data = None
    chase_count = 0
    last_chase_day = None
    last_reply_day = None
    current_committed_day = None
    status = "pending"

    for event in events:
        if event.type == "item_added":
            import json
            payload = json.loads(event.payload_json)
            if payload.get("item_id") == item_id:
                item_data = payload

        elif event.type == "chase_sent":
            import json
            payload = json.loads(event.payload_json)
            if payload.get("item_id") == item_id:
                chase_count += 1
                last_chase_day = event.ts_sim // 24

        elif event.type == "vendor_reply_received":
            import json
            payload = json.loads(event.payload_json)
            if payload.get("item_id") == item_id:
                reply_day = event.ts_sim // 24
                # Keep the latest reply day
                if last_reply_day is None or reply_day > last_reply_day:
                    last_reply_day = reply_day

        elif event.type == "commitment_changed":
            import json
            payload = json.loads(event.payload_json)
            if payload.get("item_id") == item_id:
                current_committed_day = payload.get("committed_day")

        elif event.type == "item_status_changed":
            import json
            payload = json.loads(event.payload_json)
            if payload.get("item_id") == item_id:
                status = payload.get("new_status")

    if item_data is None:
        return None

    return ItemState(
        item_id=item_id,
        item_type=item_data.get("item_type", ""),
        vendor=item_data.get("vendor", ""),
        vendor_id=item_data.get("vendor_id"),
        activity_id=item_data.get("activity_id", ""),
        due_day=item_data.get("due_day", 0),
        status=status,
        chase_count=chase_count,
        last_chase_day=last_chase_day,
        last_reply_day=last_reply_day,
        current_committed_day=current_committed_day
    )


def evaluate_chase_policy(
    item: ItemState,
    current_day: int
) -> ChaseDecision:
    """
    Evaluate chase policy for an item.

    An item should be chased when:
    - It is MORE THAN 7 simulated days late (current_day - due_day > 7)
    - It has not been chased in the last 3 simulated days

    After 2 unanswered chases:
    - Create a human escalation
    - Do not continue sending automatic chases indefinitely
    """
    # Calculate days late
    committed_day = item.current_committed_day if item.current_committed_day is not None else item.due_day
    days_late = current_day - committed_day

    # Check if item is late enough (STRICTLY MORE than 7 days)
    if days_late <= LATENESS_THRESHOLD_DAYS:
        return ChaseDecision(
            should_chase=False,
            reason=f"Item not late enough: {days_late} days late (threshold: {LATENESS_THRESHOLD_DAYS})",
            unanswered_chases=item.chase_count,
            days_late=days_late,
            days_since_last_chase=None
        )

    # Check chase cooldown
    if item.last_chase_day is not None:
        days_since_last_chase = current_day - item.last_chase_day
        if days_since_last_chase < CHASE_COOLDOWN_DAYS:
            return ChaseDecision(
                should_chase=False,
                reason=f"Chase cooldown active: {days_since_last_chase} days since last chase (cooldown: {CHASE_COOLDOWN_DAYS})",
                unanswered_chases=item.chase_count,
                days_late=days_late,
                days_since_last_chase=days_since_last_chase
            )
    else:
        days_since_last_chase = None

    # Check max unanswered chases
    if item.chase_count >= MAX_UNANSWERED_CHASES:
        return ChaseDecision(
            should_chase=False,
            reason=f"Max unanswered chases reached ({MAX_UNANSWERED_CHASES}) - escalation required",
            unanswered_chases=item.chase_count,
            days_late=days_late,
            days_since_last_chase=days_since_last_chase
        )

    # Should chase
    return ChaseDecision(
        should_chase=True,
        reason=f"Item is {days_late} days late, cooldown satisfied, {item.chase_count} previous chases",
        unanswered_chases=item.chase_count,
        days_late=days_late,
        days_since_last_chase=days_since_last_chase
    )


def get_items_eligible_for_chase(
    event_store: EventStore,
    job_id: str,
    current_day: int
) -> list[tuple[ItemState, ChaseDecision]]:
    """Get all items eligible for chase on the current day."""
    events = event_store.get_all_events(job_id)

    # Collect all item IDs
    item_ids = set()
    for event in events:
        if event.type == "item_added":
            import json
            payload = json.loads(event.payload_json)
            item_ids.add(payload.get("item_id"))

    eligible = []
    for item_id in item_ids:
        item_state = get_item_state(event_store, job_id, item_id)
        if item_state and item_state.status not in ("completed", "cancelled", "escalated"):
            decision = evaluate_chase_policy(item_state, current_day)
            if decision.should_chase:
                eligible.append((item_state, decision))

    return eligible


def check_escalation_required(
    item: ItemState
) -> tuple[bool, str]:
    """Check if an item requires human escalation."""
    if item.chase_count >= MAX_UNANSWERED_CHASES:
        return True, f"Item has {item.chase_count} unanswered chases (max: {MAX_UNANSWERED_CHASES})"
    return False, ""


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