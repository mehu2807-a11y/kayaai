"""
Quote normalization and verification for LLM-generated findings.

Implements strict verification: a finding is only verified if its
supporting quote exists as a substring of the normalized source text.
"""

from __future__ import annotations

import functools
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Optional

from pydantic import BaseModel, Field

if TYPE_CHECKING:
    from engine.envelope import Finding


class QuoteVerificationResult(BaseModel):
    """Result of quote verification."""
    verified: bool = Field(description="Whether the quote was found in source")
    normalized_quote: str = Field(description="The normalized quote that was searched for")
    normalized_source: str = Field(description="The normalized source text")
    match_position: Optional[int] = Field(default=None, description="Character position of match, if found")
    failure_reason: Optional[str] = Field(default=None, description="Why verification failed")


@dataclass(frozen=True)
class NormalizationRules:
    """Rules for quote normalization."""
    lower_case: bool = True
    collapse_whitespace: bool = True
    strip_leading_trailing: bool = True

    def apply(self, text: str) -> str:
        """Apply normalization rules to text."""
        result = text
        if self.strip_leading_trailing:
            result = result.strip()
        if self.collapse_whitespace:
            result = re.sub(r'\s+', ' ', result)
        if self.lower_case:
            result = result.lower()
        return result


DEFAULT_RULES = NormalizationRules()


def normalize_quote(quote: str, rules: NormalizationRules = DEFAULT_RULES) -> str:
    """Normalize a quote for verification."""
    return rules.apply(quote)


@functools.lru_cache(maxsize=64)
def normalize_source(source: str, rules: NormalizationRules = DEFAULT_RULES) -> str:
    """Normalize source text for verification (cached per immutable source)."""
    return rules.apply(source)


def verify_quote(
    quote: str,
    source_text: str,
    rules: NormalizationRules = DEFAULT_RULES
) -> QuoteVerificationResult:
    """
    Verify that a quote exists in the source text after normalization.

    Returns a QuoteVerificationResult with the verification outcome.
    """
    norm_quote = normalize_quote(quote, rules)
    norm_source = normalize_source(source_text, rules)

    if not norm_quote:
        return QuoteVerificationResult(
            verified=False,
            normalized_quote=norm_quote,
            normalized_source=norm_source,
            failure_reason="Empty quote after normalization"
        )

    position = norm_source.find(norm_quote)

    if position >= 0:
        return QuoteVerificationResult(
            verified=True,
            normalized_quote=norm_quote,
            normalized_source=norm_source,
            match_position=position
        )
    else:
        return QuoteVerificationResult(
            verified=False,
            normalized_quote=norm_quote,
            normalized_source=norm_source,
            failure_reason="Normalized quote not found in normalized source"
        )


class VerifiedFinding(BaseModel):
    """A finding that has passed quote verification."""
    claim: str
    quote: str
    source_doc: str
    source_page: int = 0
    confidence: float = Field(ge=0.0, le=1.0)


def verify_finding_quote(
    finding: Finding,
    source_texts: dict[str, str]
) -> tuple[Finding, QuoteVerificationResult]:
    """
    Verify a finding's evidence quotes against source texts.

    Args:
        finding: The finding to verify
        source_texts: Mapping from doc identifier to source text

    Returns:
        Tuple of (potentially updated finding, verification result for primary evidence)
    """
    if not finding.evidence:
        # No evidence to verify - mark as unverified
        updated = finding.model_copy(update={"verified": False})
        return updated, QuoteVerificationResult(
            verified=False,
            normalized_quote="",
            normalized_source="",
            failure_reason="No evidence provided"
        )

    # Verify ALL evidence pieces against source_texts
    first_result: Optional[QuoteVerificationResult] = None
    all_verified = True
    for piece in finding.evidence:
        source_text = source_texts.get(piece.doc, "")
        res = verify_quote(piece.quote, source_text)
        if first_result is None:
            first_result = res
        if not res.verified:
            all_verified = False
            first_result = res

    assert first_result is not None
    updated = finding.model_copy(update={"verified": all_verified})
    return updated, first_result