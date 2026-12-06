"""Tests for Idempotent Outbox and Mock Mail Server (M3)."""

import pytest
from data_gen.mock_mail import MockMailServer
from engine.outbox import Outbox, MockServer
from engine.events import EventStore, Event


class MockServerImpl(MockServer):
    """Mock server implementation for testing."""

    def __init__(self):
        self.mail = MockMailServer()

    def execute(self, idem_key: str, action_type: str, payload: dict) -> dict:
        return self.mail.send_email(
            idem_key=idem_key,
            job_id="test-job",
            recipient=payload.get("recipient", "test@test.com"),
            subject=payload.get("subject", "Test"),
            body=payload.get("body", "Test body"),
            ts_sim=100
        )["result_payload"]

    def check_idempotency(self, idem_key: str):
        return self.mail.check_idempotency(idem_key)


class TestMockMailServer:
    """Test mock mail server idempotency."""

    def test_send_email_records_message(self):
        server = MockMailServer()
        result = server.send_email(
            idem_key="key1",
            job_id="job1",
            recipient="vendor@test.com",
            subject="Test Subject",
            body="Test Body",
            ts_sim=100
        )
        assert result["success"] is True
        assert "message_id" in result["result_payload"]
        assert server.get_message_count("job1") == 1

    def test_idempotent_send(self):
        """Test same idem_key doesn't create duplicate messages."""
        server = MockMailServer()
        server.send_email("key1", "job1", "a@b.com", "Subj", "Body", 100)
        result = server.send_email("key1", "job1", "a@b.com", "Subj", "Body", 100)

        assert result["duplicate"] is True
        assert server.get_message_count("job1") == 1
        assert server.get_duplicate_count() == 0

    def test_check_idempotency(self):
        server = MockMailServer()
        assert server.check_idempotency("new-key") is None

        server.send_email("key1", "job1", "a@b.com", "Subj", "Body", 100)
        result = server.check_idempotency("key1")
        assert result is not None
        assert result["success"] is True


class TestOutbox:
    """Test outbox pattern."""

    def test_enqueue_and_execute(self, event_store, job_id):
        outbox = Outbox(event_store, MockServerImpl())
        result = outbox.execute_action(
            job_id=job_id,
            action_type="send_email",
            target="vendor@test.com",
            payload={"subject": "Test", "body": "Test"},
            ts_sim=100,
            approval_id="appr-1"
        )
        assert result.success is True

        # Check intent and result events recorded
        events = event_store.get_all_events(job_id)
        intent_events = [e for e in events if e.type == "outbox_intent"]
        result_events = [e for e in events if e.type == "outbox_result"]
        assert len(intent_events) == 1
        assert len(result_events) == 1

    def test_idempotent_execution(self, event_store, job_id):
        """Test outbox doesn't execute same action twice - idempotency key prevents duplicates."""
        outbox = Outbox(event_store, MockServerImpl())

        # Execute once
        result1 = outbox.execute_action(job_id, "send_email", "vendor@test.com", {"subject": "Test"}, 100, "appr-1")
        assert result1.success is True

        # Simulate a retry of the SAME intent by manually creating an intent event with the same idem_key
        import json
        intent_event = Event(
            seq=0, ts_sim=100, job_id=job_id, type="outbox_intent",
            payload_json=json.dumps({
                "idem_key": result1.idem_key,
                "action_type": "send_email",
                "target": "vendor@test.com",
                "payload": {"subject": "Test"},
                "intent_version": 1,  # Same version as first
            }, sort_keys=True),
            idem_key=result1.idem_key
        )
        event_store.append(intent_event)

        # Now execute with the same idem_key - should find existing result
        intent = outbox.enqueue_action(job_id, "send_email", "vendor@test.com", {"subject": "Test"}, 100, "appr-1")
        # The above will create a NEW intent_version (2), so let's manually construct the intent
        from engine.outbox import OutboxIntent
        manual_intent = OutboxIntent(
            idem_key=result1.idem_key,
            job_id=job_id,
            action_type="send_email",
            target="vendor@test.com",
            payload={"subject": "Test"},
            intent_version=1,
            ts_sim=100,
            approval_id="appr-1"
        )
        result2 = outbox.execute_intent(manual_intent)

        # Should find existing result and return it
        assert result2.success is True
        assert result2.idem_key == result1.idem_key

    def test_reconcile_on_startup(self, event_store, job_id):
        """Test startup reconciliation recovers pending intents."""
        outbox = Outbox(event_store, MockServerImpl())

        # Add intent without result
        import json
        intent_event = Event(
            seq=0, ts_sim=100, job_id=job_id, type="outbox_intent",
            payload_json=json.dumps({
                "idem_key": "key-recon", "action_type": "send_email",
                "target": "vendor@test.com", "payload": {"subject": "Test"},
                "intent_version": 1,
            }, sort_keys=True),
            idem_key="key-recon"
        )
        event_store.append(intent_event)

        # Reconcile - should execute the pending action
        results = outbox.reconcile_on_startup(job_id)
        assert len(results) == 1
        assert results[0].success is True


class TestMockServerProtocol:
    """Test mock server protocol for outbox."""

    def test_server_persists_actions(self):
        """Test mock server persists action records."""
        server = MockMailServer()
        server.send_email("key1", "job1", "a@b.com", "Subj", "Body", 100)

        # Check idempotency works across "process restarts"
        record = server.check_idempotency("key1")
        assert record is not None
        assert record["success"] is True

    def test_recovery_queries_server(self, event_store, job_id):
        """Test recovery queries mock server for existing actions."""
        mail_server = MockMailServer()
        outbox = Outbox(event_store, mail_server)

        # Directly execute on mail server (simulating previous process)
        mail_server.send_email("recovered-key", job_id, "vendor@test.com", "Subj", "Body", 100)

        # Add intent event (simulating it was recorded before crash)
        import json
        intent_event = Event(
            seq=0, ts_sim=100, job_id=job_id, type="outbox_intent",
            payload_json=json.dumps({
                "idem_key": "recovered-key", "action_type": "send_email",
                "target": "vendor@test.com", "payload": {"subject": "Subj"},
                "intent_version": 1,
            }, sort_keys=True),
            idem_key="recovered-key"
        )
        event_store.append(intent_event)

        # Reconcile
        results = outbox.reconcile_on_startup(job_id)

        # Should find existing result and append recovered result event
        assert len(results) == 1
        events = event_store.get_all_events(job_id)
        recovered_events = [e for e in events if e.type == "outbox_result" and "recovered" in e.payload_json]
        assert len(recovered_events) == 1