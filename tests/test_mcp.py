"""Integration tests for MCP server tools."""

import pytest
from pathlib import Path

from engine.config import get_settings


class TestMCPServer:
    """Test MCP server tools via direct calls."""

    def test_start_job_creates_durable_job(self, tmp_path):
        """Test that start_job creates a durable job with events."""
        # Set environment to use temp directory
        import os
        os.environ["DATABASE_PATH"] = str(tmp_path / "test.db")
        os.environ["AUTO_APPROVE_IN_TESTS"] = "true"

        # Clear cached settings
        get_settings.cache_clear()

        # Reset global state
        from engine.server import _job_stores, _job_counter
        _job_stores.clear()
        _job_counter = 0

        from engine.server import start_job, get_state, get_log

        result = start_job("Chase late submittals for the project")

        assert "result" in result
        assert "job_id" in result["result"]
        job_id = result["result"]["job_id"]
        assert job_id.startswith("job-")
        assert result["result"]["status"] == "running"
        assert result["result"]["items_count"] == 40  # From generate_world

        # Verify state
        state = get_state(job_id)
        assert state["result"]["job_id"] == job_id
        assert state["result"]["current_day"] == 0
        assert len(state["result"]["items"]) == 40

        # Verify log
        log = get_log(job_id)
        assert len(log["result"]["events"]) > 0
        event_types = [e["type"] for e in log["result"]["events"]]
        assert "job_created" in event_types
        assert "job_started" in event_types

    def test_advance_clock_processes_chases(self, tmp_path):
        """Test that advance_clock processes chase decisions."""
        import os
        os.environ["DATABASE_PATH"] = str(tmp_path / "test.db")
        os.environ["AUTO_APPROVE_IN_TESTS"] = "true"

        get_settings.cache_clear()

        from engine.server import _job_stores, _job_counter
        _job_stores.clear()
        _job_counter = 0

        from engine.server import start_job, advance_clock, get_log

        start = start_job("Chase late submittals")
        job_id = start["result"]["job_id"]

        # Advance to day 20 (past 7-day lateness threshold)
        result = advance_clock(job_id, days=20)

        assert result["result"]["current_day"] == 20
        assert result["result"]["actions"]["chases_sent"] > 0

        # Verify chases in log
        log = get_log(job_id)
        event_types = [e["type"] for e in log["result"]["events"]]
        assert "chase_sent" in event_types
        assert "approval_requested" in event_types
        assert "outbox_intent" in event_types

    def test_envelope_structure(self, tmp_path):
        """Test that all tools return standard MCP envelope."""
        import os
        os.environ["DATABASE_PATH"] = str(tmp_path / "test.db")
        os.environ["AUTO_APPROVE_IN_TESTS"] = "true"

        get_settings.cache_clear()

        from engine.server import _job_stores, _job_counter
        _job_stores.clear()
        _job_counter = 0

        from engine.server import start_job, advance_clock, get_state, get_log

        result = start_job("Chase late submittals")
        job_id = result["result"]["job_id"]

        # Check envelope structure for all tools
        for result in [start_job("Chase late purchase orders"), get_state(job_id), get_log(job_id), advance_clock(job_id, 1)]:
            assert "schema_version" in result
            assert "result" in result
            assert "findings" in result
            assert "confidence" in result
            assert "needs_human" in result
            assert "model" in result
            assert "cost_usd" in result
            assert "latency_ms" in result
            assert "needs_human_reason" in result

    def test_approval_gate_enforcement(self, tmp_path):
        """Test that approval gates prevent unapproved actions."""
        import os
        os.environ["DATABASE_PATH"] = str(tmp_path / "test.db")
        os.environ["AUTO_APPROVE_IN_TESTS"] = "false"  # Disable auto-approval

        get_settings.cache_clear()

        import engine.server as server_module
        server_module._job_stores.clear()
        server_module._job_counter = 0

        from engine.server import start_job, advance_clock

        start = start_job("Chase late submittals")
        job_id = start["result"]["job_id"]

        # Advance - should create approval requests but NOT execute
        result = advance_clock(job_id, days=20)

        # No emails should be sent without approval
        assert result["result"]["actions"]["emails_sent"] == 0

    def test_deterministic_job_ids(self, tmp_path):
        """Test that job IDs are deterministic."""
        import os
        os.environ["DATABASE_PATH"] = str(tmp_path / "test.db")
        os.environ["AUTO_APPROVE_IN_TESTS"] = "true"

        get_settings.cache_clear()

        import engine.server as server_module
        server_module._job_stores.clear()
        server_module._job_counter = 0

        from engine.server import start_job

        result1 = start_job("Chase late submittals, first package")
        result2 = start_job("Chase late submittals, second package")

        assert result1["result"]["job_id"] == "job-000001"
        assert result2["result"]["job_id"] == "job-000002"