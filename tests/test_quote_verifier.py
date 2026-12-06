"""Tests for Quote Verifier (M0)."""

import pytest
from engine.quote_verifier import (
    normalize_quote,
    normalize_source,
    verify_quote,
    QuoteVerificationResult,
    verify_finding_quote,
    NormalizationRules,
)
from engine.envelope import Finding, Evidence


class TestNormalization:
    """Test quote normalization rules."""

    def test_lowercase(self):
        assert normalize_quote("HELLO WORLD") == "hello world"

    def test_collapse_whitespace(self):
        assert normalize_quote("hello   world") == "hello world"
        assert normalize_quote("hello\n\tworld") == "hello world"

    def test_strip_whitespace(self):
        assert normalize_quote("  hello world  ") == "hello world"

    def test_all_rules(self):
        assert normalize_quote("  HELLO   WORLD  ") == "hello world"

    def test_custom_rules(self):
        rules = NormalizationRules(lower_case=False, collapse_whitespace=False, strip_leading_trailing=False)
        assert normalize_quote("  HELLO   WORLD  ", rules) == "  HELLO   WORLD  "

    def test_normalize_source_same_rules(self):
        source = "  The vendor said: 'targeting next week, subject to approval'  "
        norm = normalize_source(source)
        assert norm == "the vendor said: 'targeting next week, subject to approval'"


class TestQuoteVerification:
    """Test quote verification logic."""

    def test_exact_match(self):
        quote = "targeting next week, subject to approval"
        source = "The vendor replied: targeting next week, subject to approval"
        result = verify_quote(quote, source)
        assert result.verified is True
        assert result.match_position is not None

    def test_case_insensitive(self):
        quote = "TARGETING NEXT WEEK"
        source = "targeting next week"
        result = verify_quote(quote, source)
        assert result.verified is True

    def test_whitespace_tolerant(self):
        quote = "targeting   next week"
        source = "targeting next week"
        result = verify_quote(quote, source)
        assert result.verified is True

    def test_quote_not_found(self):
        quote = "will deliver tomorrow"
        source = "targeting next week, subject to approval"
        result = verify_quote(quote, source)
        assert result.verified is False
        assert result.failure_reason == "Normalized quote not found in normalized source"

    def test_empty_quote_fails(self):
        quote = ""
        source = "some text"
        result = verify_quote(quote, source)
        assert result.verified is False
        assert result.failure_reason == "Empty quote after normalization"

    def test_partial_match(self):
        quote = "targeting next week"
        source = "We are targeting next week, subject to approval"
        result = verify_quote(quote, source)
        assert result.verified is True

    def test_special_chars(self):
        quote = "day 10"
        source = "We will deliver on day 10."
        result = verify_quote(quote, source)
        assert result.verified is True


class TestFindingVerification:
    """Test finding quote verification."""

    def test_finding_verified(self):
        finding = Finding(
            id="f1",
            claim="Vendor confirmed",
            evidence=[Evidence(doc="reply1", quote="targeting next week, subject to approval")],
            confidence=0.9,
            verified=False
        )
        source_texts = {"reply1": "The vendor said: targeting next week, subject to approval"}
        updated, result = verify_finding_quote(finding, source_texts)
        assert updated.verified is True
        assert result.verified is True

    def test_finding_unverified(self):
        finding = Finding(
            id="f1",
            claim="Vendor confirmed",
            evidence=[Evidence(doc="reply1", quote="will deliver tomorrow")],
            confidence=0.9,
            verified=False
        )
        source_texts = {"reply1": "The vendor said: targeting next week, subject to approval"}
        updated, result = verify_finding_quote(finding, source_texts)
        assert updated.verified is False
        assert result.verified is False

    def test_finding_no_evidence(self):
        finding = Finding(id="f1", claim="Test", evidence=[], confidence=0.5, verified=False)
        source_texts = {"reply1": "some text"}
        updated, result = verify_finding_quote(finding, source_texts)
        assert updated.verified is False
        assert result.failure_reason == "No evidence provided"

    def test_finding_missing_source(self):
        finding = Finding(
            id="f1",
            claim="Test",
            evidence=[Evidence(doc="missing", quote="test")],
            confidence=0.5,
            verified=False
        )
        source_texts = {"reply1": "some text"}
        updated, result = verify_finding_quote(finding, source_texts)
        assert updated.verified is False
        assert result.verified is False