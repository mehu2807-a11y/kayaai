"""Decide whether a plain-language request matches a supported construction job."""

from __future__ import annotations

import re
from dataclasses import dataclass

SUPPORTED_JOB_TYPES = (
    "expedite_procurement",
    "schedule_risk_audit",
    "order_procurement",
    "rfi_tracking",
)

_DISALLOWED_ACTION_RE = re.compile(
    r"\b(design|logo|artwork|draw|paint|poem|story|delete|erase|drop|refund|payroll|salary|hire|fire|vacation|weather|expedition)\b",
    re.IGNORECASE,
)

_EXPEDITE_INTENT_RE = re.compile(
    r"\b(chase|expedit(?:e|ed|ing)|follow[\s-]?up|overdue|late|delinquent|track(?:ing)?|remind(?:er)?)\b",
    re.IGNORECASE,
)
_PROCUREMENT_DOMAIN_RE = re.compile(
    r"\b(submittal(?:s)?|purchase[\s-]?order(?:s)?|po|pos|vendor(?:s)?|supplier(?:s)?|deliver(?:y|ies)|procurement|material(?:s)?)\b",
    re.IGNORECASE,
)
_AUDIT_INTENT_RE = re.compile(
    r"\b(audit|assess|analy[sz]e|rank|check|inspect|report|evaluate|review)\b",
    re.IGNORECASE,
)
_SCHEDULE_DOMAIN_RE = re.compile(
    r"\b(schedule|critical[\s-]?path|float|slip|delay(?:s)?|cpm|milestone(?:s)?)\b",
    re.IGNORECASE,
)
_ORDER_INTENT_RE = re.compile(
    r"\b(place(?:\s+(?:a|an))?(?:\s+(?:rush|replacement|new))?\s+order|reorder|re-order|procure|buy|issue\s+(?:a\s+)?po)\b",
    re.IGNORECASE,
)
_RFI_INTENT_RE = re.compile(
    r"\b(rfi(?:s)?|request(?:s)?\s+for\s+information|engineer(?:ing)?\s+response(?:s)?|inspection(?:s)?)\b",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class JobIntakeResult:
    """Structured outcome of intake triage."""

    accepted: bool
    job_type: str | None
    reason: str
    supported_jobs: tuple[str, ...] = SUPPORTED_JOB_TYPES


def classify_job_intent(job_text: str) -> JobIntakeResult:
    """Route plain-language requests to a supported construction job or refuse cleanly."""
    text = (job_text or "").strip()
    if not text:
        return JobIntakeResult(False, None, "Empty job request.")

    if _DISALLOWED_ACTION_RE.search(text):
        return JobIntakeResult(
            False,
            None,
            "Request asks for an unsupported or destructive action outside construction job scope.",
        )

    if _ORDER_INTENT_RE.search(text) and _PROCUREMENT_DOMAIN_RE.search(text):
        return JobIntakeResult(True, "order_procurement", "Matched procurement order workflow.")

    if _RFI_INTENT_RE.search(text) and (
        _EXPEDITE_INTENT_RE.search(text) or _AUDIT_INTENT_RE.search(text) or _SCHEDULE_DOMAIN_RE.search(text)
    ):
        return JobIntakeResult(True, "rfi_tracking", "Matched RFI / inspection tracking workflow.")

    if _EXPEDITE_INTENT_RE.search(text) and _PROCUREMENT_DOMAIN_RE.search(text):
        return JobIntakeResult(True, "expedite_procurement", "Matched submittal / PO expediting workflow.")

    if _AUDIT_INTENT_RE.search(text) and (_SCHEDULE_DOMAIN_RE.search(text) or _PROCUREMENT_DOMAIN_RE.search(text)):
        return JobIntakeResult(True, "schedule_risk_audit", "Matched read-only schedule risk audit workflow.")

    return JobIntakeResult(
        False,
        None,
        "The request is not a supported construction expediting, order, RFI, or schedule-risk job.",
    )


def job_is_expediting(job_text: str) -> bool:
    """True when the text maps to any supported construction expediting/audit job."""
    return classify_job_intent(job_text).accepted
