"""Decide whether a plain-language request is an expediting job."""

from __future__ import annotations

# The agent only runs the chase. Anything else is handed back.
_TERMS = (
    "chase",
    "expedit",
    "submittal",
    "purchase order",
    "purchase-order",
)


def job_is_expediting(job_text: str) -> bool:
    """True when the text asks to chase late submittals or purchase orders."""
    lowered = job_text.lower()
    return any(term in lowered for term in _TERMS)
