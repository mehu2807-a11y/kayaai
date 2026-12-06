"""Tests for Event Store and Projections (M1)."""

import pytest
import json
from engine.events import (
    EventStore,
    Event,
    deterministic_json_dumps,
    compute_checksum,
    make_idem_key,
)
from engine.projections import JobProjection, OutboxProjection


class TestEventStore:
    """Test event store append and retrieval."""

    def test_append_and_get(self, event_store, job_id):
        """Test appending and retrieving events."""
        event = Event(
            seq=0, ts_sim=100, job_id=job_id,
            type="test_event", payload_json='{"key": "value"}', idem_key=None
        )
        seq = event_store.append(event)
        assert seq > 0

        events = event_store.get_all_events(job_id)
        assert len(events) == 1
        assert events[0].type == "test_event"
        assert events[0].payload_json == '{"key": "value"}'

    def test_sequence_order(self, event_store, job_id):
        """Test events are returned in sequence order."""
        for i in range(5):
            event = Event(
                seq=0, ts_sim=i * 24, job_id=job_id,
                type=f"event_{i}", payload_json='{}', idem_key=None
            )
            event_store.append(event)

        events = event_store.get_all_events(job_id)
        assert len(events) == 5
        for i, e in enumerate(events):
            assert e.type == f"event_{i}"
            assert e.seq == i + 1

    def test_get_events_after_seq(self, event_store, job_id):
        """Test incremental event retrieval."""
        for i in range(5):
            event = Event(seq=0, ts_sim=i, job_id=job_id, type="e", payload_json='{}', idem_key=None)
            event_store.append(event)

        events = event_store.get_events(job_id, after_seq=3)
        assert len(events) == 2
        assert events[0].seq == 4
        assert events[1].seq == 5

    def test_get_last_seq(self, event_store, job_id):
        """Test getting last sequence number."""
        assert event_store.get_last_seq(job_id) == 0
        event = Event(seq=0, ts_sim=0, job_id=job_id, type="e", payload_json='{}', idem_key=None)
        event_store.append(event)
        assert event_store.get_last_seq(job_id) == 1

    def test_get_by_idem_key(self, event_store, job_id):
        """Test finding event by idempotency key."""
        event = Event(
            seq=0, ts_sim=0, job_id=job_id, type="e",
            payload_json='{}', idem_key="test-key-123"
        )
        event_store.append(event)

        found = event_store.get_event_by_idem_key("test-key-123")
        assert found is not None
        assert found.idem_key == "test-key-123"

        not_found = event_store.get_event_by_idem_key("nonexistent")
        assert not_found is None


class TestDeterminism:
    """Test deterministic serialization and checksums."""

    def test_json_deterministic(self):
        """Test JSON dumps are deterministic."""
        obj1 = {"b": 2, "a": 1, "c": [3, 1, 2]}
        obj2 = {"a": 1, "c": [3, 1, 2], "b": 2}
        assert deterministic_json_dumps(obj1) == deterministic_json_dumps(obj2)

    def test_checksum_consistent(self):
        """Test checksum is consistent for same input."""
        data = "hello world"
        assert compute_checksum(data) == compute_checksum(data)

    def test_idem_key_stable(self):
        """Test idempotency key is stable."""
        key1 = make_idem_key("job1", "send_email", "vendor@test.com", 1)
        key2 = make_idem_key("job1", "send_email", "vendor@test.com", 1)
        assert key1 == key2
        assert len(key1) == 32

    def test_idem_key_different_inputs(self):
        """Test different inputs produce different keys."""
        key1 = make_idem_key("job1", "send_email", "a@b.com", 1)
        key2 = make_idem_key("job2", "send_email", "a@b.com", 1)
        assert key1 != key2


class TestJobProjection:
    """Test job projection rebuild and checksum."""

    def test_initial_state(self, job_projection):
        """Test initial projection state."""
        state = job_projection.initial_state()
        assert state.status == "pending"
        assert len(state.items) == 0

    def test_apply_job_created(self, job_projection, event_store, job_id):
        """Test applying job_created event."""
        event = Event(
            seq=0, ts_sim=0, job_id=job_id, type="job_created",
            payload_json='{"job_text": "Test job"}', idem_key=None
        )
        event_store.append(event)

        state = job_projection.rebuild()
        assert state.status == "created"
        assert state.job_text == "Test job"

    def test_apply_item_added(self, job_projection, event_store, job_id):
        """Test applying item_added event."""
        event = Event(
            seq=0, ts_sim=0, job_id=job_id, type="item_added",
            payload_json=json.dumps({
                "item_id": "I001", "item_type": "submittal",
                "vendor": "Test Vendor", "activity_id": "A01", "due_day": 10
            }), idem_key=None
        )
        event_store.append(event)

        state = job_projection.rebuild()
        assert len(state.items) == 1
        assert state.items["I001"]["vendor"] == "Test Vendor"

    def test_apply_chase_sent(self, job_projection, event_store, job_id):
        """Test applying chase_sent event."""
        # Add item first
        event_store.append(Event(
            seq=0, ts_sim=0, job_id=job_id, type="item_added",
            payload_json=json.dumps({"item_id": "I001", "item_type": "po", "vendor": "V", "activity_id": "A", "due_day": 1}),
            idem_key=None
        ))
        # Add chase
        event_store.append(Event(
            seq=0, ts_sim=24 * 10, job_id=job_id, type="chase_sent",
            payload_json=json.dumps({"item_id": "I001"}), idem_key=None
        ))

        state = job_projection.rebuild()
        assert state.items["I001"]["chase_count"] == 1
        assert state.items["I001"]["last_chase_day"] == 10

    def test_checksum_save_and_verify(self, job_projection, event_store, job_id):
        """Test checksum save and verification."""
        event_store.append(Event(
            seq=0, ts_sim=0, job_id=job_id, type="job_created",
            payload_json='{"job_text": "Test"}', idem_key=None
        ))

        job_projection.rebuild()
        checksum = job_projection.save_checksum()
        assert len(checksum) == 64  # SHA256 hex

        assert job_projection.verify_checksum() is True

    def test_corrupted_checksum_detected(self, job_projection, event_store, job_id):
        """Test that corrupted checksum is detected."""
        event_store.append(Event(
            seq=0, ts_sim=0, job_id=job_id, type="job_created",
            payload_json='{"job_text": "Test"}', idem_key=None
        ))

        job_projection.rebuild()
        job_projection.save_checksum()

        # Corrupt the checksum
        event_store.save_projection_checksum("job", job_id, "corrupted")
        assert job_projection.verify_checksum() is False

    def test_rebuild_deterministic(self, job_projection, event_store, job_id):
        """Test that rebuild produces identical state."""
        event_store.append(Event(
            seq=0, ts_sim=0, job_id=job_id, type="job_created",
            payload_json='{"job_text": "Test"}', idem_key=None
        ))

        state1 = job_projection.rebuild()
        checksum1 = job_projection.compute_checksum()

        state2 = job_projection.rebuild()
        checksum2 = job_projection.compute_checksum()

        assert checksum1 == checksum2
        assert state1.version == state2.version


class TestOutboxProjection:
    """Test outbox projection."""

    def test_intent_and_result(self, outbox_projection, event_store, job_id):
        """Test outbox intent and result events."""
        event_store.append(Event(
            seq=0, ts_sim=0, job_id=job_id, type="outbox_intent",
            payload_json=json.dumps({"idem_key": "key1", "action_type": "send_email", "target": "test@test.com"}),
            idem_key="key1"
        ))

        state = outbox_projection.rebuild()
        assert "key1" in state.pending_intents

        event_store.append(Event(
            seq=0, ts_sim=0, job_id=job_id, type="outbox_result",
            payload_json=json.dumps({"idem_key": "key1", "action_type": "send_email", "success": True, "result_payload": {"message_id": "msg1"}}),
            idem_key="key1"
        ))

        state = outbox_projection.rebuild()
        assert "key1" not in state.pending_intents
        assert "key1" in state.completed_actions