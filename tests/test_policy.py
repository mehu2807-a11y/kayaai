"""Tests for Chase Policy and Escalation (M7)."""

import pytest
from engine.policy import (
    evaluate_chase_policy,
    get_items_eligible_for_chase,
    check_escalation_required,
    get_item_state,
    ItemState,
    LATENESS_THRESHOLD_DAYS,
    CHASE_COOLDOWN_DAYS,
    MAX_UNANSWERED_CHASES,
)
from engine.events import EventStore, Event


class TestChasePolicy:
    """Test deterministic chase policy evaluation."""

    def test_not_late_enough(self):
        """Test item not late enough to chase (7 days = NOT late enough)."""
        item = ItemState(
            item_id="I1", item_type="po", vendor="V1", activity_id="A1",
            due_day=10, status="pending", chase_count=0,
            last_chase_day=None, last_reply_day=None, current_committed_day=None
        )
        decision = evaluate_chase_policy(item, current_day=17)  # 7 days late (NOT more than 7)
        assert decision.should_chase is False
        assert "not late enough" in decision.reason.lower()
        assert decision.days_late == 7

    def test_exactly_7_days_not_chased(self):
        """Test item at exactly 7 days late is NOT chased (strict >7)."""
        item = ItemState(
            item_id="I1", item_type="po", vendor="V1", activity_id="A1",
            due_day=10, status="pending", chase_count=0,
            last_chase_day=None, last_reply_day=None, current_committed_day=None
        )
        decision = evaluate_chase_policy(item, current_day=17)  # 7 days late
        assert decision.should_chase is False

    def test_8_days_late_chased(self):
        """Test item at 8 days late IS chased (strict >7)."""
        item = ItemState(
            item_id="I1", item_type="po", vendor="V1", activity_id="A1",
            due_day=10, status="pending", chase_count=0,
            last_chase_day=None, last_reply_day=None, current_committed_day=None
        )
        decision = evaluate_chase_policy(item, current_day=18)  # 8 days late
        assert decision.should_chase is True
        assert decision.days_late == 8

    def test_late_enough_chase(self):
        """Test item late enough to chase."""
        item = ItemState(
            item_id="I1", item_type="po", vendor="V1", activity_id="A1",
            due_day=10, status="pending", chase_count=0,
            last_chase_day=None, last_reply_day=None, current_committed_day=None
        )
        decision = evaluate_chase_policy(item, current_day=20)  # 10 days late
        assert decision.should_chase is True
        assert decision.days_late == 10

    def test_chase_cooldown(self):
        """Test chase cooldown prevents frequent chases."""
        item = ItemState(
            item_id="I1", item_type="po", vendor="V1", activity_id="A1",
            due_day=10, status="pending", chase_count=1,
            last_chase_day=18, last_reply_day=None, current_committed_day=None
        )
        decision = evaluate_chase_policy(item, current_day=20)  # 2 days since last chase
        assert decision.should_chase is False
        assert "cooldown" in decision.reason.lower()
        assert decision.days_since_last_chase == 2

    def test_cooldown_expired(self):
        """Test chase allowed after cooldown expires."""
        item = ItemState(
            item_id="I1", item_type="po", vendor="V1", activity_id="A1",
            due_day=10, status="pending", chase_count=1,
            last_chase_day=15, last_reply_day=None, current_committed_day=None
        )
        decision = evaluate_chase_policy(item, current_day=20)  # 5 days since last chase
        assert decision.should_chase is True

    def test_max_unanswered_chases(self):
        """Test escalation after max unanswered chases."""
        item = ItemState(
            item_id="I1", item_type="po", vendor="V1", activity_id="A1",
            due_day=10, status="pending", chase_count=2,
            last_chase_day=15, last_reply_day=None, current_committed_day=None
        )
        decision = evaluate_chase_policy(item, current_day=20)
        assert decision.should_chase is False
        assert "max unanswered chases" in decision.reason.lower()

    def test_committed_day_late(self):
        """Test lateness based on committed day, not just due day."""
        item = ItemState(
            item_id="I1", item_type="po", vendor="V1", activity_id="A1",
            due_day=10, status="pending", chase_count=0,
            last_chase_day=None, last_reply_day=None, current_committed_day=15
        )
        # 8 days past committed day (more than 7 days late threshold)
        decision = evaluate_chase_policy(item, current_day=23)
        assert decision.days_late == 8
        assert decision.should_chase is True

    def test_first_chase_no_cooldown(self):
        """Test first chase has no cooldown."""
        item = ItemState(
            item_id="I1", item_type="po", vendor="V1", activity_id="A1",
            due_day=10, status="pending", chase_count=0,
            last_chase_day=None, last_reply_day=None, current_committed_day=None
        )
        decision = evaluate_chase_policy(item, current_day=20)
        assert decision.should_chase is True
        assert decision.days_since_last_chase is None

    def test_escalation_check(self):
        """Test escalation detection."""
        item = ItemState(
            item_id="I1", item_type="po", vendor="V1", activity_id="A1",
            due_day=10, status="pending", chase_count=2,
            last_chase_day=15, last_reply_day=None, current_committed_day=None
        )
        needs_esc, reason = check_escalation_required(item)
        assert needs_esc is True
        assert "2 unanswered chases" in reason

        item2 = ItemState(
            item_id="I2", item_type="po", vendor="V2", activity_id="A2",
            due_day=10, status="pending", chase_count=1,
            last_chase_day=15, last_reply_day=None, current_committed_day=None
        )
        needs_esc, reason = check_escalation_required(item2)
        assert needs_esc is False


class TestGetItemsEligibleForChase:
    """Test getting eligible items from event store."""

    def test_eligible_items(self, event_store, job_id):
        """Test items eligible for chase."""
        # Add item
        event_store.append(Event(
            seq=0, ts_sim=0, job_id=job_id, type="item_added",
            payload_json='{"item_id": "I1", "item_type": "po", "vendor": "V1", "activity_id": "A1", "due_day": 10}',
            idem_key=None
        ))

        # Advance time to day 20
        eligible = get_items_eligible_for_chase(event_store, job_id, current_day=20)
        assert len(eligible) == 1
        assert eligible[0][0].item_id == "I1"

    def test_item_with_chase_cooldown(self, event_store, job_id):
        """Test item in cooldown not eligible."""
        event_store.append(Event(
            seq=0, ts_sim=0, job_id=job_id, type="item_added",
            payload_json='{"item_id": "I1", "item_type": "po", "vendor": "V1", "activity_id": "A1", "due_day": 10}',
            idem_key=None
        ))
        # Add recent chase
        event_store.append(Event(
            seq=0, ts_sim=18*24, job_id=job_id, type="chase_sent",
            payload_json='{"item_id": "I1"}', idem_key=None
        ))

        eligible = get_items_eligible_for_chase(event_store, job_id, current_day=20)
        assert len(eligible) == 0

    def test_item_escalated_not_eligible(self, event_store, job_id):
        """Test escalated items not eligible."""
        event_store.append(Event(
            seq=0, ts_sim=0, job_id=job_id, type="item_added",
            payload_json='{"item_id": "I1", "item_type": "po", "vendor": "V1", "activity_id": "A1", "due_day": 10}',
            idem_key=None
        ))
        event_store.append(Event(
            seq=0, ts_sim=15*24, job_id=job_id, type="chase_sent",
            payload_json='{"item_id": "I1"}', idem_key=None
        ))
        event_store.append(Event(
            seq=0, ts_sim=18*24, job_id=job_id, type="chase_sent",
            payload_json='{"item_id": "I1"}', idem_key=None
        ))

        eligible = get_items_eligible_for_chase(event_store, job_id, current_day=20)
        assert len(eligible) == 0

    def test_completed_items_not_eligible(self, event_store, job_id):
        """Test completed items not eligible."""
        event_store.append(Event(
            seq=0, ts_sim=0, job_id=job_id, type="item_added",
            payload_json='{"item_id": "I1", "item_type": "po", "vendor": "V1", "activity_id": "A1", "due_day": 10}',
            idem_key=None
        ))
        event_store.append(Event(
            seq=0, ts_sim=15*24, job_id=job_id, type="item_status_changed",
            payload_json='{"item_id": "I1", "new_status": "completed"}', idem_key=None
        ))

        eligible = get_items_eligible_for_chase(event_store, job_id, current_day=20)
        assert len(eligible) == 0


class TestReplyHandling:
    """Test reply handling in policy."""

    def test_reply_resets_eligibility(self, event_store, job_id):
        """Test vendor reply resets chase cooldown logic."""
        event_store.append(Event(
            seq=0, ts_sim=0, job_id=job_id, type="item_added",
            payload_json='{"item_id": "I1", "item_type": "po", "vendor": "V1", "activity_id": "A1", "due_day": 10}',
            idem_key=None
        ))
        # Chase sent
        event_store.append(Event(
            seq=0, ts_sim=18*24, job_id=job_id, type="chase_sent",
            payload_json='{"item_id": "I1"}', idem_key=None
        ))
        # Vendor replied
        event_store.append(Event(
            seq=0, ts_sim=19*24, job_id=job_id, type="vendor_reply_received",
            payload_json='{"item_id": "I1"}', idem_key=None
        ))

        # Item should still be eligible if late and reply doesn't resolve
        eligible = get_items_eligible_for_chase(event_store, job_id, current_day=20)
        # Reply doesn't automatically make item eligible - still needs cooldown
        # This test verifies the logic doesn't break

    def test_duplicate_reply_no_double_chase(self, event_store, job_id):
        """Test duplicate replies don't cause double processing."""
        event_store.append(Event(
            seq=0, ts_sim=0, job_id=job_id, type="item_added",
            payload_json='{"item_id": "I1", "item_type": "po", "vendor": "V1", "activity_id": "A1", "due_day": 10}',
            idem_key=None
        ))
        # Two duplicate replies
        event_store.append(Event(
            seq=0, ts_sim=15*24, job_id=job_id, type="vendor_reply_received",
            payload_json='{"item_id": "I1"}', idem_key="reply-1"
        ))
        event_store.append(Event(
            seq=0, ts_sim=15*24, job_id=job_id, type="vendor_reply_received",
            payload_json='{"item_id": "I1"}', idem_key="reply-1"
        ))

        eligible = get_items_eligible_for_chase(event_store, job_id, current_day=20)
        # Should not cause issues in evaluation
        item_state = get_item_state(event_store, job_id, "I1")
        assert item_state.chase_count == 0

    def test_out_of_order_replies(self, event_store, job_id):
        """Test out-of-order replies handled deterministically."""
        event_store.append(Event(
            seq=0, ts_sim=0, job_id=job_id, type="item_added",
            payload_json='{"item_id": "I1", "item_type": "po", "vendor": "V1", "activity_id": "A1", "due_day": 10}',
            idem_key=None
        ))
        # Reply at day 10
        event_store.append(Event(
            seq=0, ts_sim=10*24, job_id=job_id, type="vendor_reply_received",
            payload_json='{"item_id": "I1"}', idem_key=None
        ))
        # Earlier reply at day 5 (out of order)
        event_store.append(Event(
            seq=0, ts_sim=5*24, job_id=job_id, type="vendor_reply_received",
            payload_json='{"item_id": "I1"}', idem_key=None
        ))

        item_state = get_item_state(event_store, job_id, "I1")
        # Should have last_reply_day = 10 (latest)
        assert item_state.last_reply_day == 10

    def test_commitment_changed_event(self, event_store, job_id):
        """Test commitment changed event updates item state."""
        event_store.append(Event(
            seq=0, ts_sim=0, job_id=job_id, type="item_added",
            payload_json='{"item_id": "I1", "item_type": "po", "vendor": "V1", "activity_id": "A1", "due_day": 10}',
            idem_key=None
        ))
        event_store.append(Event(
            seq=0, ts_sim=10*24, job_id=job_id, type="commitment_changed",
            payload_json='{"item_id": "I1", "committed_day": 15}', idem_key=None
        ))
        event_store.append(Event(
            seq=0, ts_sim=15*24, job_id=job_id, type="commitment_changed",
            payload_json='{"item_id": "I1", "committed_day": 18}', idem_key=None
        ))

        item_state = get_item_state(event_store, job_id, "I1")
        # Latest committed day
        assert item_state.current_committed_day == 18