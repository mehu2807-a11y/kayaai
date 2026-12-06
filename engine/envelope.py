"""
Standard MCP Response Envelope for all tool outputs.

Every MCP tool must return this envelope for consistent validation and metadata.
"""

from __future__ import annotations

from pydantic import BaseModel, Field, field_validator
from typing import Any, Optional


class Evidence(BaseModel):
    """Supporting evidence for a finding."""
    doc: str = Field(description="Document identifier")
    page: int = Field(default=0, description="Page number (1-indexed), 0 if not applicable")
    quote: str = Field(description="Exact supporting quote from the source")
    bbox: Optional[list[float]] = Field(default=None, description="Bounding box [x0, y0, x1, y1] if visual")


class Finding(BaseModel):
    """A verified finding with supporting evidence."""
    id: str = Field(description="Unique finding identifier")
    claim: str = Field(description="The claim being made")
    evidence: list[Evidence] = Field(default_factory=list, description="Supporting evidence")
    confidence: float = Field(ge=0.0, le=1.0, description="Confidence in the finding")
    verified: bool = Field(description="Whether the finding has been quote-verified")

    @field_validator('evidence', mode='before')
    @classmethod
    def ensure_evidence_list(cls, v):
        if v is None:
            return []
        return v


class MCPResponse(BaseModel):
    """
    Standard MCP Response Envelope.

    All tools must return this structure for consistent validation,
    traceability, and cost/latency tracking.
    """
    schema_version: str = Field(default="1.0", description="Envelope schema version")
    result: dict[str, Any] = Field(default_factory=dict, description="Tool-specific result payload")
    findings: list[Finding] = Field(default_factory=list, description="Verified findings with evidence")
    confidence: float = Field(default=0.0, ge=0.0, le=1.0, description="Overall confidence in the response")
    needs_human: bool = Field(default=False, description="Whether human review is required")
    needs_human_reason: Optional[str] = Field(default=None, description="Reason human review is needed")
    model: str = Field(default="", description="Model identifier used (empty for deterministic tools)")
    cost_usd: float = Field(default=0.0, ge=0.0, description="Cost in USD for LLM calls")
    latency_ms: int = Field(default=0, ge=0, description="Latency in milliseconds")

    def model_dump_envelope(self) -> dict[str, Any]:
        """Dump as dict with all fields (including nulls per spec)."""
        return self.model_dump(mode='json')


def make_deterministic_response(
    result: dict[str, Any],
    confidence: float = 1.0,
    findings: Optional[list[Finding]] = None,
    needs_human: bool = False,
    needs_human_reason: Optional[str] = None,
    model: str = "",
    latency_ms: int = 0,
) -> MCPResponse:
    """Create a response for deterministic (non-LLM) tools."""
    return MCPResponse(
        schema_version="1.0",
        result=result,
        findings=findings or [],
        confidence=confidence,
        needs_human=needs_human,
        needs_human_reason=needs_human_reason,
        model=model,
        cost_usd=0.0,
        latency_ms=latency_ms,
    )


def make_llm_response(
    result: dict[str, Any],
    findings: list[Finding],
    model: str,
    cost_usd: float,
    latency_ms: int,
    confidence: float = 0.0,
    needs_human: bool = False,
    needs_human_reason: Optional[str] = None
) -> MCPResponse:
    """Create a response for LLM-based tools with metadata."""
    return MCPResponse(
        schema_version="1.0",
        result=result,
        findings=findings,
        confidence=confidence,
        needs_human=needs_human,
        needs_human_reason=needs_human_reason,
        model=model,
        cost_usd=cost_usd,
        latency_ms=latency_ms
    )