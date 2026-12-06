"""Shared test fixtures."""

from __future__ import annotations

import pytest
import tempfile
from pathlib import Path

from engine.config import Settings
from engine.events import EventStore, Event
from engine.clock import SimulatedClock
from engine.projections import JobProjection, OutboxProjection
from engine.outbox import Outbox, MockServer
from engine.approval import ApprovalGate
from data_gen.mock_mail import MockMailServer
from data_gen.vendors import VendorSimulator, Vendor, VendorBehavior
from data_gen.make_world import generate_world


@pytest.fixture
def temp_db_path():
    """Provide a temporary database path."""
    with tempfile.TemporaryDirectory() as tmpdir:
        yield Path(tmpdir) / "test.db"


@pytest.fixture
def event_store(temp_db_path):
    """Provide an EventStore instance."""
    return EventStore(temp_db_path)


@pytest.fixture
def job_id():
    """Provide a test job ID."""
    return "test-job-001"


@pytest.fixture
def clock(event_store, job_id):
    """Provide a simulated clock."""
    return SimulatedClock(event_store, job_id)


@pytest.fixture
def job_projection(event_store, job_id):
    """Provide a job projection."""
    return JobProjection("job", job_id, event_store)


@pytest.fixture
def outbox_projection(event_store, job_id):
    """Provide an outbox projection."""
    return OutboxProjection("outbox", job_id, event_store)


@pytest.fixture
def mock_mail_server():
    """Provide a mock mail server."""
    return MockMailServer()


@pytest.fixture
def outbox(event_store, mock_mail_server):
    """Provide an outbox with mock mail server."""
    return Outbox(event_store, mock_mail_server)


@pytest.fixture
def approval_gate(event_store):
    """Provide an approval gate with auto-approval for tests."""
    return ApprovalGate(event_store, auto_approve_in_tests=True)


@pytest.fixture
def world_data():
    """Provide generated world data."""
    return generate_world(seed=42)


@pytest.fixture
def sample_schedule():
    """Provide a sample schedule for CPM tests."""
    from engine.risk import Activity, Schedule
    schedule = Schedule()
    schedule.add_activity(Activity("A", "Activity A", 5, ()))
    schedule.add_activity(Activity("B", "Activity B", 3, ("A",)))
    schedule.add_activity(Activity("C", "Activity C", 4, ("A",)))
    schedule.add_activity(Activity("D", "Activity D", 2, ("B", "C")))
    return schedule