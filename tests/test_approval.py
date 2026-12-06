"""Tests for Approval Gates (M8)."""

import pytest
from engine.approval import ApprovalGate, ApprovalStatus
from engine.events import EventStore, Event


class TestApprovalGate:
    """Test approval gate for irreversible actions."""

    def test_irreversible_actions_require_approval(self, event_store, job_id):
        gate = ApprovalGate(event_store, auto_approve_in_tests=False)
        assert gate.require_approval("send_email") is True
        assert gate.require_approval("place_order") is True
        assert gate.require_approval("other_action") is False

    def test_auto_approve_in_tests(self, event_store, job_id):
        gate = ApprovalGate(event_store, auto_approve_in_tests=True)
        record = gate.request_approval(job_id, "send_email", "vendor@test.com", {}, 100)

        assert record.status == ApprovalStatus.APPROVED
        assert record.decided_by == "auto-approve-test"

    def test_pending_approval_without_auto(self, event_store, job_id):
        gate = ApprovalGate(event_store, auto_approve_in_tests=False)
        record = gate.request_approval(job_id, "send_email", "vendor@test.com", {}, 100)

        assert record.status == ApprovalStatus.PENDING
        assert record.decided_by is None

    def test_approval_decided(self, event_store, job_id):
        gate = ApprovalGate(event_store, auto_approve_in_tests=False)
        record = gate.request_approval(job_id, "send_email", "vendor@test.com", {}, 100)

        # Decide approval
        decided = gate.decide(record.approval_id, job_id, "approved", "human", 100)
        assert decided.status == ApprovalStatus.APPROVED
        assert decided.decided_by == "human"

    def test_rejection_decided(self, event_store, job_id):
        gate = ApprovalGate(event_store, auto_approve_in_tests=False)
        record = gate.request_approval(job_id, "send_email", "vendor@test.com", {}, 100)

        decided = gate.decide(record.approval_id, job_id, "rejected", "human", 100, "Not needed")
        assert decided.status == ApprovalStatus.REJECTED
        assert decided.reason == "Not needed"

    def test_check_approval(self, event_store, job_id):
        gate = ApprovalGate(event_store, auto_approve_in_tests=True)
        record = gate.request_approval(job_id, "send_email", "vendor@test.com", {}, 100)

        checked = gate.check_approval(record.approval_id, job_id)
        assert checked is not None
        assert checked.status == ApprovalStatus.APPROVED

    def test_check_nonexistent_approval(self, event_store, job_id):
        gate = ApprovalGate(event_store, auto_approve_in_tests=True)
        checked = gate.check_approval("nonexistent", job_id)
        assert checked is None

    def test_can_execute_approved(self, event_store, job_id):
        gate = ApprovalGate(event_store, auto_approve_in_tests=True)
        record = gate.request_approval(job_id, "send_email", "vendor@test.com", {}, 100)

        can_exec, reason = gate.can_execute(record.approval_id, job_id)
        assert can_exec is True
        assert "approved" in reason.lower()

    def test_can_execute_rejected(self, event_store, job_id):
        gate = ApprovalGate(event_store, auto_approve_in_tests=False)
        record = gate.request_approval(job_id, "send_email", "vendor@test.com", {}, 100)
        gate.decide(record.approval_id, job_id, "rejected", "human", 100)

        can_exec, reason = gate.can_execute(record.approval_id, job_id)
        assert can_exec is False
        assert "rejected" in reason.lower()

    def test_can_execute_pending(self, event_store, job_id):
        gate = ApprovalGate(event_store, auto_approve_in_tests=False)
        record = gate.request_approval(job_id, "send_email", "vendor@test.com", {}, 100)

        can_exec, reason = gate.can_execute(record.approval_id, job_id)
        assert can_exec is False
        assert "pending" in reason.lower()

    def test_pending_action_never_executes(self, event_store, job_id):
        """Test that pending actions are never executed."""
        gate = ApprovalGate(event_store, auto_approve_in_tests=False)
        record = gate.request_approval(job_id, "send_email", "vendor@test.com", {}, 100)

        # Without explicit approval, can_execute returns False
        can_exec, _ = gate.can_execute(record.approval_id, job_id)
        assert can_exec is False

        # Even if we try to "execute" manually, the gate prevents it
        # (This is a policy enforcement test - the engine should check gate.can_execute())

    def test_rejected_action_never_executes(self, event_store, job_id):
        """Test that rejected actions are never executed."""
        gate = ApprovalGate(event_store, auto_approve_in_tests=False)
        record = gate.request_approval(job_id, "send_email", "vendor@test.com", {}, 100)
        gate.decide(record.approval_id, job_id, "rejected", "human", 100, "Policy violation")

        can_exec, _ = gate.can_execute(record.approval_id, job_id)
        assert can_exec is False

    def test_approval_events_recorded(self, event_store, job_id):
        """Test approval events are properly recorded."""
        gate = ApprovalGate(event_store, auto_approve_in_tests=False)
        record = gate.request_approval(job_id, "send_email", "vendor@test.com", {"test": "data"}, 100)

        # Check approval_requested event
        events = event_store.get_all_events(job_id)
        request_events = [e for e in events if e.type == "approval_requested"]
        assert len(request_events) == 1

        import json
        payload = json.loads(request_events[0].payload_json)
        assert payload["approval_id"] == record.approval_id
        assert payload["action_type"] == "send_email"
        assert payload["target"] == "vendor@test.com"
        assert payload["payload"] == {"test": "data"}

        # Decide
        gate.decide(record.approval_id, job_id, "approved", "human", 100)

        # Check approval_decided event
        events = event_store.get_all_events(job_id)
        decided_events = [e for e in events if e.type == "approval_decided"]
        assert len(decided_events) == 1

        payload = json.loads(decided_events[0].payload_json)
        assert payload["approval_id"] == record.approval_id
        assert payload["decision"] == "approved"
        assert payload["decided_by"] == "human"