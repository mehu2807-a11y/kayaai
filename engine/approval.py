"""
Approval gates for irreversible actions.

The following actions are irreversible and require approval:
- send_email
- place_order

Both require an approval record with status 'approved' before execution.
Auto-approval is permitted only in explicitly configured tests.
"""

from __future__ import annotations

import json
import uuid
from dataclasses import dataclass
from enum import Enum
from typing import Optional

from engine.events import Event, EventStore


class ApprovalStatus(str, Enum):
    """Status of an approval request."""
    PENDING = "pending"
    APPROVED = "approved"
    REJECTED = "rejected"


@dataclass(frozen=True)
class ApprovalRecord:
    """Record of an approval decision."""
    approval_id: str
    job_id: str
    action_type: str
    target: str
    status: ApprovalStatus
    decided_by: Optional[str]
    ts_sim: int
    reason: Optional[str] = None


class ApprovalGate:
    """
    Manages approval gates for irreversible actions.

    Production execution must never silently bypass approval.
    Auto-approval is permitted only in explicitly configured tests.
    """

    IRREVERSIBLE_ACTIONS = {"send_email", "place_order"}

    def __init__(self, event_store: EventStore, auto_approve_in_tests: bool = False):
        self.event_store = event_store
        self.auto_approve_in_tests = auto_approve_in_tests

    def request_approval(
        self,
        job_id: str,
        action_type: str,
        target: str,
        payload: dict,
        ts_sim: int
    ) -> ApprovalRecord:
        """
        Request approval for an irreversible action.

        Creates a pending approval record. The action cannot execute
        until explicitly approved.
        """
        approval_id = str(uuid.uuid4())[:8]

        # Check if auto-approval is enabled (tests only)
        if self.auto_approve_in_tests:
            status = ApprovalStatus.APPROVED
            decided_by = "auto-approve-test"
        else:
            status = ApprovalStatus.PENDING
            decided_by = None

        record = ApprovalRecord(
            approval_id=approval_id,
            job_id=job_id,
            action_type=action_type,
            target=target,
            status=status,
            decided_by=decided_by,
            ts_sim=ts_sim
        )

        # Append approval requested event (embed ts_sim inside payload too for fast lookup)
        event = Event(
            seq=0,
            ts_sim=ts_sim,
            job_id=job_id,
            type="approval_requested",
            payload_json=json.dumps({
                "approval_id": approval_id,
                "action_type": action_type,
                "target": target,
                "payload": payload,
                "status": status.value,
                "auto_approved": self.auto_approve_in_tests,
                "ts_sim": ts_sim,
            }, sort_keys=True),
            idem_key=f"approval-{approval_id}"
        )
        self.event_store.append(event)

        return record

    def decide(
        self,
        approval_id: str,
        job_id: str,
        decision: str,
        decided_by: str,
        ts_sim: int,
        reason: Optional[str] = None
    ) -> ApprovalRecord:
        """
        Record an approval or rejection decision.

        Args:
            approval_id: The approval request ID
            job_id: The job ID
            decision: "approved" or "rejected"
            decided_by: Who made the decision
            ts_sim: Simulated timestamp
            reason: Optional reason for the decision
        """
        status = ApprovalStatus.APPROVED if decision == "approved" else ApprovalStatus.REJECTED

        # Append approval decided event
        event = Event(
            seq=0,
            ts_sim=ts_sim,
            job_id=job_id,
            type="approval_decided",
            payload_json=json.dumps({
                "approval_id": approval_id,
                "decision": decision,
                "decided_by": decided_by,
                "reason": reason
            }, sort_keys=True),
            idem_key=f"approval-decision-{approval_id}"
        )
        self.event_store.append(event)

        return ApprovalRecord(
            approval_id=approval_id,
            job_id=job_id,
            action_type="",  # Would need to fetch from request
            target="",
            status=status,
            decided_by=decided_by,
            ts_sim=ts_sim,
            reason=reason
        )

    def check_approval(self, approval_id: str, job_id: str) -> Optional[ApprovalRecord]:
        """
        Check the status of an approval request.

        Returns the ApprovalRecord if found, None otherwise.
        """
        events = self.event_store.get_all_events(job_id)

        approval_data = None
        approval_ts_sim = 0
        decision_data = None

        for event in events:
            if event.type == "approval_requested":
                payload = json.loads(event.payload_json)
                if payload.get("approval_id") == approval_id:
                    approval_data = payload
                    approval_ts_sim = payload.get("ts_sim", event.ts_sim)
            elif event.type == "approval_decided":
                payload = json.loads(event.payload_json)
                if payload.get("approval_id") == approval_id and decision_data is None:
                    decision_data = payload

        if approval_data is None:
            return None

        # Determine final status
        if decision_data:
            status = ApprovalStatus.APPROVED if decision_data["decision"] == "approved" else ApprovalStatus.REJECTED
            decided_by = decision_data.get("decided_by")
            reason = decision_data.get("reason")
        else:
            status = ApprovalStatus(approval_data.get("status", "pending"))
            decided_by = "auto-approve-test" if approval_data.get("auto_approved") else None
            reason = None

        return ApprovalRecord(
            approval_id=approval_id,
            job_id=job_id,
            action_type=approval_data.get("action_type", ""),
            target=approval_data.get("target", ""),
            status=status,
            decided_by=decided_by,
            ts_sim=approval_ts_sim,
            reason=reason
        )

    def can_execute(self, approval_id: str, job_id: str) -> tuple[bool, str]:
        """
        Check if an action can be executed based on approval status.

        Returns (can_execute, reason).
        """
        record = self.check_approval(approval_id, job_id)

        if record is None:
            return False, "Approval record not found"

        if record.status == ApprovalStatus.APPROVED:
            return True, "Action approved"

        if record.status == ApprovalStatus.REJECTED:
            return False, f"Action rejected: {record.reason or 'No reason provided'}"

        return False, "Action pending approval"

    def require_approval(self, action_type: str) -> bool:
        """Check if an action type requires approval."""
        return action_type in self.IRREVERSIBLE_ACTIONS