"""Tests for LLM Reply Reader (M6)."""

import pytest
from engine.reader import (
    classify_vendor_reply,
    draft_chase_email,
    get_llm_client,
    FakeLLMClient,
    ReplyClassification,
)
from engine.quote_verifier import verify_quote
from engine.envelope import MCPResponse


class TestFakeLLMClient:
    """Test deterministic fake LLM client."""

    def test_classify_confirmed_date(self):
        client = FakeLLMClient(seed=42)
        result = client.classify_reply(
            "We confirm delivery will be on day 10.",
            {}
        )
        assert result.classification == ReplyClassification.CONFIRMED_DATE
        assert result.extracted_date == 10
        assert "day 10" in result.quote.lower()

    def test_classify_tentative(self):
        client = FakeLLMClient(seed=42)
        result = client.classify_reply(
            "We are targeting next week, subject to approval.",
            {}
        )
        assert result.classification == ReplyClassification.TENTATIVE
        assert "targeting next week" in result.quote.lower()

    def test_classify_refusal(self):
        client = FakeLLMClient(seed=42)
        result = client.classify_reply(
            "We cannot deliver this item.",
            {}
        )
        assert result.classification == ReplyClassification.REFUSAL

    def test_classify_unrelated(self):
        client = FakeLLMClient(seed=42)
        result = client.classify_reply(
            "Thank you for your email.",
            {}
        )
        assert result.classification == ReplyClassification.UNRELATED

    def test_classify_vague_reply_exact(self):
        """Test the required vague reply example."""
        client = FakeLLMClient(seed=42)
        result = client.classify_reply(
            "We are targeting next week, subject to approval.",
            {}
        )
        assert result.classification == ReplyClassification.TENTATIVE
        assert "targeting next week, subject to approval" in result.quote.lower()

    def test_draft_email(self):
        client = FakeLLMClient(seed=42)
        draft = client.draft_email({
            "item_id": "I001",
            "vendor": "Test Vendor",
            "vendor_email": "vendor@test.com",
            "days_late": 10,
            "item_type": "submittal",
        })
        assert "I001" in draft.subject
        assert "10" in draft.body
        assert "Test Vendor" in draft.body


class TestClassifyVendorReply:
    """Test classify_vendor_reply with verification."""

    def test_classify_verified(self):
        llm = FakeLLMClient()
        classified, verification, response = classify_vendor_reply(
            reply_text="We confirm delivery on day 12.",
            source_doc="reply-1",
            context={"item_id": "I001"},
            llm_client=llm
        )
        assert classified.classification == ReplyClassification.CONFIRMED_DATE
        assert verification.verified is True
        assert response.confidence > 0

    def test_classify_unverified_quote(self):
        """Test classification with quote that doesn't match source."""
        class BadFakeLLM(FakeLLMClient):
            def classify_reply(self, reply_text: str, context: dict):
                result = super().classify_reply(reply_text, context)
                # Return a quote that's NOT in the source
                return type(result)(
                    classification=ReplyClassification.CONFIRMED_DATE,
                    quote="will deliver tomorrow",
                    confidence=0.9,
                    extracted_date=10
                )

        llm = BadFakeLLM()
        classified, verification, response = classify_vendor_reply(
            reply_text="We confirm delivery on day 12.",
            source_doc="reply-1",
            context={"item_id": "I001"},
            llm_client=llm
        )
        assert verification.verified is False
        assert response.needs_human is True
        assert "quote not found" in response.needs_human_reason.lower()

    def test_classify_no_evidence(self):
        """Test classification with no evidence quote."""
        class EmptyQuoteLLM(FakeLLMClient):
            def classify_reply(self, reply_text: str, context: dict):
                result = super().classify_reply(reply_text, context)
                return type(result)(
                    classification=result.classification,
                    quote="",
                    confidence=0.5,
                    extracted_date=None
                )

        llm = EmptyQuoteLLM()
        classified, verification, response = classify_vendor_reply(
            reply_text="We confirm delivery.",
            source_doc="reply-1",
            context={"item_id": "I001"},
            llm_client=llm
        )
        assert verification.verified is False
        assert response.needs_human is True


class TestDraftChaseEmail:
    """Test email drafting."""

    def test_draft_email(self):
        llm = FakeLLMClient()
        draft, response = draft_chase_email({
            "item_id": "I001",
            "vendor": "Test Vendor",
            "vendor_email": "vendor@test.com",
            "days_late": 10,
            "item_type": "submittal",
        }, llm)

        assert "I001" in draft.subject
        assert "Test Vendor" in draft.body
        assert "10" in draft.body
        assert response.confidence == 1.0


class TestQuoteVerificationIntegration:
    """Test quote verification integration with classification."""

    def test_verified_quote_in_response(self):
        llm = FakeLLMClient()
        _, _, response = classify_vendor_reply(
            reply_text="targeting next week, subject to approval",
            source_doc="reply-1",
            context={"item_id": "I001"},
            llm_client=llm
        )

        # Check response has findings with evidence
        assert len(response.findings) > 0
        finding = response.findings[0]
        assert finding.verified is True
        assert len(finding.evidence) > 0
        assert "targeting next week" in finding.evidence[0].quote.lower()

    def test_mcp_envelope_structure(self):
        llm = FakeLLMClient()
        _, _, response = classify_vendor_reply(
            reply_text="Confirmed day 10.",
            source_doc="reply-1",
            context={"item_id": "I001"},
            llm_client=llm
        )

        # Verify envelope structure
        assert response.schema_version == "1.0"
        assert "classification" in response.result
        assert response.model == "fake-llm-v1"
        assert response.cost_usd >= 0
        assert response.latency_ms >= 0