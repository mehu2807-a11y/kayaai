"""Tests for MCP Response Envelope (M0)."""

import pytest
from engine.envelope import MCPResponse, Finding, Evidence, make_deterministic_response


class TestEnvelope:
    """Test MCP Response Envelope validation."""

    def test_envelope_defaults(self):
        """Test envelope with minimal required fields."""
        resp = MCPResponse(result={"key": "value"})
        assert resp.schema_version == "1.0"
        assert resp.findings == []
        assert resp.confidence == 0.0
        assert resp.needs_human is False
        assert resp.needs_human_reason is None
        assert resp.model == ""
        assert resp.cost_usd == 0.0
        assert resp.latency_ms == 0

    def test_envelope_with_findings(self):
        """Test envelope with findings."""
        finding = Finding(
            id="f1",
            claim="Test claim",
            evidence=[Evidence(doc="doc1", quote="test quote")],
            confidence=0.95,
            verified=True
        )
        resp = MCPResponse(result={}, findings=[finding], confidence=0.95)
        assert len(resp.findings) == 1
        assert resp.findings[0].verified is True

    def test_envelope_needs_human(self):
        """Test envelope with needs_human flag."""
        resp = MCPResponse(
            result={},
            needs_human=True,
            needs_human_reason="Quote verification failed"
        )
        assert resp.needs_human is True
        assert resp.needs_human_reason == "Quote verification failed"

    def test_envelope_model_dump(self):
        """Test envelope serialization."""
        resp = MCPResponse(result={"key": "value"}, model="test-model", cost_usd=0.01, latency_ms=100)
        data = resp.model_dump_envelope()
        assert data["schema_version"] == "1.0"
        assert data["result"] == {"key": "value"}
        assert data["model"] == "test-model"
        assert data["cost_usd"] == 0.01
        assert data["latency_ms"] == 100

    def test_envelope_includes_null(self):
        """Test that None fields are included as null in serialization per spec."""
        resp = MCPResponse(result={})
        data = resp.model_dump_envelope()
        # Per spec, needs_human_reason should be present as null
        assert data["needs_human_reason"] is None
        assert data["needs_human"] is False

    def test_deterministic_response(self):
        """Test deterministic response factory."""
        resp = make_deterministic_response({"job_id": "123"})
        assert resp.model == ""
        assert resp.cost_usd == 0.0
        assert resp.latency_ms == 0
        assert resp.confidence == 1.0

    def test_confidence_bounds(self):
        """Test confidence is bounded 0-1."""
        with pytest.raises(ValueError):
            MCPResponse(result={}, confidence=1.5)
        with pytest.raises(ValueError):
            MCPResponse(result={}, confidence=-0.1)

    def test_evidence_bbox_optional(self):
        """Test evidence with and without bbox."""
        ev1 = Evidence(doc="d", quote="q")
        assert ev1.bbox is None
        ev2 = Evidence(doc="d", quote="q", bbox=[0.0, 1.0, 2.0, 3.0])
        assert ev2.bbox == [0.0, 1.0, 2.0, 3.0]

    def test_empty_findings_is_list(self):
        """Test empty findings is represented as empty list."""
        resp = MCPResponse(result={}, findings=[])
        assert resp.findings == []
        data = resp.model_dump_envelope()
        assert data["findings"] == []