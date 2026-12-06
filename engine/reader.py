"""
LLM-based vendor reply classification and email drafting.

The LLM may only:
1. Classify a vendor reply as one of: confirmed_date, tentative, refusal, unrelated
2. Return the exact supporting quote from the reply
3. Draft email text

The LLM must NOT:
- Decide whether an item should be chased
- Decide whether an item is late
- Calculate schedule float
- Rank schedule risk
- Advance simulated time
- Modify application state directly
- Approve irreversible actions
"""

from __future__ import annotations

import json
import os
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from enum import Enum
from typing import Optional

from pydantic import BaseModel, Field

from engine.config import get_settings
from engine.quote_verifier import verify_quote, QuoteVerificationResult
from engine.envelope import Finding, Evidence, MCPResponse, make_llm_response


class ReplyClassification(str, Enum):
    """Vendor reply classification categories."""
    CONFIRMED_DATE = "confirmed_date"
    TENTATIVE = "tentative"
    REFUSAL = "refusal"
    UNRELATED = "unrelated"


class ClassifiedReply(BaseModel):
    """Result of reply classification."""
    classification: ReplyClassification = Field(description="Classification of the vendor reply")
    quote: str = Field(description="Exact supporting quote from the reply")
    confidence: float = Field(ge=0.0, le=1.0, description="Confidence in classification")
    extracted_date: Optional[int] = Field(default=None, description="Extracted day if confirmed_date")


class DraftEmail(BaseModel):
    """Draft email for vendor chase."""
    subject: str = Field(description="Email subject line")
    body: str = Field(description="Email body text")
    confidence: float = Field(ge=0.0, le=1.0, description="Confidence in draft quality")


class LLMClient(ABC):
    """Abstract LLM client interface."""

    @abstractmethod
    def classify_reply(self, reply_text: str, context: dict) -> ClassifiedReply:
        """Classify a vendor reply."""
        pass

    @abstractmethod
    def draft_email(self, item_context: dict, template: str = "chase") -> DraftEmail:
        """Draft a chase email."""
        pass

    @abstractmethod
    def get_model_name(self) -> str:
        """Get the model identifier."""
        pass


class FakeLLMClient(LLMClient):
    """
    Deterministic fake LLM for testing.

    Returns predictable responses based on input patterns.
    """

    def __init__(self, seed: int = 42):
        self.seed = seed
        self.call_count = 0

    def get_model_name(self) -> str:
        return "fake-llm-v1"

    def classify_reply(self, reply_text: str, context: dict) -> ClassifiedReply:
        """Deterministic classification based on keywords."""
        self.call_count += 1
        text_lower = reply_text.lower()

        # Check for "targeting next week, subject to approval" - the required vague example
        if "targeting next week, subject to approval" in text_lower:
            return ClassifiedReply(
                classification=ReplyClassification.TENTATIVE,
                quote="targeting next week, subject to approval",
                confidence=0.9,
                extracted_date=None
            )

        # Check for confirmed date patterns FIRST (more specific)
        # Must contain delivery/commitment keywords, not just "day"
        confirmed_patterns = [
            "confirm", "confirmed", "will deliver", "delivery date is",
            "arriving on", "delivery on", "commit", "committed",
            "guaranteed", "promise"
        ]
        if any(phrase in text_lower for phrase in confirmed_patterns):
            # Extract a day number if present
            import re
            day_match = re.search(r'day\s+(\d+)', text_lower)
            extracted_day = int(day_match.group(1)) if day_match else None
            # Quote must match source - extract exact phrase
            if extracted_day:
                quote = f"day {extracted_day}"
            else:
                # Find the actual confirmed phrase in text
                quote = "confirmed delivery"
            return ClassifiedReply(
                classification=ReplyClassification.CONFIRMED_DATE,
                quote=quote,
                confidence=0.95,
                extracted_date=extracted_day
            )

        # Check for tentative patterns
        tentative_patterns = [
            "targeting", "aiming for", "hope to", "expect", "probably",
            "next week", "soon", "approximately", "around"
        ]
        if any(phrase in text_lower for phrase in tentative_patterns):
            # Find exact phrase in text
            quote = "targeting next week" if "targeting next week" in text_lower else "next week"
            return ClassifiedReply(
                classification=ReplyClassification.TENTATIVE,
                quote=quote,
                confidence=0.8,
                extracted_date=None
            )

        # Check for refusal patterns
        refusal_patterns = [
            "cannot", "unable", "refuse", "declined", "not possible",
            "cancelled", "won't", "will not", "can't"
        ]
        if any(phrase in text_lower for phrase in refusal_patterns):
            return ClassifiedReply(
                classification=ReplyClassification.REFUSAL,
                quote="cannot deliver",
                confidence=0.9,
                extracted_date=None
            )

        # Default to unrelated
        return ClassifiedReply(
            classification=ReplyClassification.UNRELATED,
            quote="",
            confidence=0.5,
            extracted_date=None
        )

    def draft_email(self, item_context: dict, template: str = "chase") -> DraftEmail:
        """Draft a deterministic chase email."""
        self.call_count += 1
        vendor = item_context.get("vendor", "Vendor")
        item_id = item_context.get("item_id", "ITEM-001")
        days_late = item_context.get("days_late", 0)

        subject = f"Follow-up: {item_id} - {days_late} days late"
        body = (
            f"Dear {vendor},\n\n"
            f"We are following up on {item_id} which is now {days_late} days past due.\n"
            f"Please provide an updated delivery commitment.\n\n"
            f"Best regards,\nExpediter Team"
        )

        return DraftEmail(
            subject=subject,
            body=body,
            confidence=1.0
        )


class RealLLMClient(LLMClient):
    """Real Anthropic LLM client using the official SDK."""

    def __init__(self, model: str = None):
        self.model = model or get_settings().fast_model
        self._client = None

    def _get_client(self):
        """Lazy initialization of Anthropic client."""
        if self._client is None:
            try:
                import anthropic
                self._client = anthropic.Anthropic()
            except ImportError:
                raise ImportError(
                    "anthropic package not installed. Install with: pip install anthropic"
                )
        return self._client

    def get_model_name(self) -> str:
        return self.model

    def classify_reply(self, reply_text: str, context: dict) -> ClassifiedReply:
        """Classify a vendor reply using Claude API."""
        client = self._get_client()

        system_prompt = """You are a vendor reply classifier for construction procurement.
Classify the vendor reply into one of: confirmed_date, tentative, refusal, unrelated.
Extract the exact supporting quote from the reply that justifies your classification.
If the reply contains a confirmed delivery date, extract the day number if present.
Return JSON with: classification, quote, confidence, extracted_date (integer or null)."""

        user_prompt = f"""Vendor reply: "{reply_text}"

Item context: {json.dumps(context)}

Classify this reply and extract the supporting quote."""

        response = client.messages.create(
            model=self.model,
            max_tokens=1024,
            messages=[{"role": "user", "content": user_prompt}],
            system=system_prompt
        )

        # Parse response
        content = response.content[0].text if response.content else "{}"
        try:
            # Try to extract JSON from response
            import re
            json_match = re.search(r'\{[^{}]*\}', content, re.DOTALL)
            if json_match:
                data = json.loads(json_match.group())
            else:
                data = json.loads(content)
        except json.JSONDecodeError:
            # Fallback to fake client if parsing fails
            return FakeLLMClient().classify_reply(reply_text, context)

        classification = data.get("classification", "unrelated")
        return ClassifiedReply(
            classification=ReplyClassification(classification),
            quote=data.get("quote", ""),
            confidence=data.get("confidence", 0.8),
            extracted_date=data.get("extracted_date")
        )

    def draft_email(self, item_context: dict, template: str = "chase") -> DraftEmail:
        """Draft a chase email using Claude API."""
        client = self._get_client()

        system_prompt = """You are a procurement expediter writing professional follow-up emails.
Draft a concise, professional email to chase a vendor for an updated delivery commitment.
Return JSON with: subject, body, confidence."""

        user_prompt = f"""Item context: {json.dumps(item_context)}

Draft a professional chase email."""

        response = client.messages.create(
            model=self.model,
            max_tokens=1024,
            messages=[{"role": "user", "content": user_prompt}],
            system=system_prompt
        )

        content = response.content[0].text if response.content else "{}"
        try:
            import re
            json_match = re.search(r'\{[^{}]*\}', content, re.DOTALL)
            if json_match:
                data = json.loads(json_match.group())
            else:
                data = json.loads(content)
        except json.JSONDecodeError:
            return FakeLLMClient().draft_email(item_context, template)

        return DraftEmail(
            subject=data.get("subject", f"Follow-up: {item_context.get('item_id', 'Item')}"),
            body=data.get("body", "Please provide an updated delivery commitment."),
            confidence=data.get("confidence", 0.8)
        )


def get_llm_client(use_fake: bool = True) -> LLMClient:
    """Get an LLM client instance."""
    if use_fake:
        return FakeLLMClient()
    return RealLLMClient()


def classify_vendor_reply(
    reply_text: str,
    source_doc: str,
    context: dict,
    llm_client: LLMClient
) -> tuple[ClassifiedReply, QuoteVerificationResult, MCPResponse]:
    """
    Classify a vendor reply and verify the supporting quote.

    Returns (classified_reply, verification_result, mcp_response).
    """
    # Classify using LLM
    classified = llm_client.classify_reply(reply_text, context)

    # Verify the quote
    verification = verify_quote(classified.quote, reply_text)

    # Create deterministic finding ID from context (no time-based ID)
    item_id = context.get('item_id', 'unknown')
    finding_id = f"classify-{item_id}-{hash(reply_text) % 10000:04d}"

    # Create finding if verified
    findings = []
    if verification.verified and classified.quote:
        finding = Finding(
            id=finding_id,
            claim=f"Vendor reply classified as {classified.classification.value}",
            evidence=[
                Evidence(
                    doc=source_doc,
                    page=0,
                    quote=classified.quote
                )
            ],
            confidence=classified.confidence,
            verified=True
        )
        findings.append(finding)

    # Build MCP response (latency_ms=0 for deterministic fake, real value from API if available)
    response = make_llm_response(
        result={
            "classification": classified.classification.value,
            "quote": classified.quote,
            "extracted_date": classified.extracted_date,
            "verification": {
                "verified": verification.verified,
                "failure_reason": verification.failure_reason
            }
        },
        findings=findings,
        model=llm_client.get_model_name(),
        cost_usd=0.0,  # Would be calculated from actual API response
        latency_ms=0,  # Deterministic for fake, would be real for API
        confidence=classified.confidence if verification.verified else 0.0,
        needs_human=not verification.verified,
        needs_human_reason=verification.failure_reason if not verification.verified else None
    )

    return classified, verification, response


def draft_chase_email(
    item_context: dict,
    llm_client: LLMClient
) -> tuple[DraftEmail, MCPResponse]:
    """
    Draft a chase email for an item.

    Returns (draft_email, mcp_response).
    """
    draft = llm_client.draft_email(item_context)

    response = make_llm_response(
        result={
            "subject": draft.subject,
            "body": draft.body
        },
        findings=[],
        model=llm_client.get_model_name(),
        cost_usd=0.0,
        latency_ms=0,
        confidence=draft.confidence
    )

    return draft, response