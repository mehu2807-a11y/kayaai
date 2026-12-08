"""Cite every schedule-risk claim back to the immutable project files."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from engine.envelope import Evidence, Finding
from engine.quote_verifier import verify_quote
from engine.risk import (
    Activity,
    Schedule,
    compute_cascade_project_delay,
    compute_downstream_counts,
    find_missing_activity_items,
    rank_items_by_risk,
)

POLICY_MODEL = "deterministic-policy-v1"
INFERRED_CONFIDENCE = 0.6


def public_world(world_data: dict[str, Any]) -> dict[str, Any]:
    """Drop sealed ground truth and loader metadata."""
    return {
        key: value
        for key, value in world_data.items()
        if key != "ground_truth" and not key.startswith("_")
    }


def source_paths(world_data: dict[str, Any]) -> tuple[str, str]:
    project_dir = world_data.get("_project_dir", "sample_data")
    return f"{project_dir}/world.json", f"{project_dir}/schedule.json"


def document_texts(world_data: dict[str, Any], root: Path | None = None) -> dict[str, str]:
    """Load immutable disk files when available, falling back to canonical JSON."""
    public = public_world(world_data)
    world_doc, schedule_doc = source_paths(world_data)
    if root is not None:
        w_path = root / world_doc
        s_path = root / schedule_doc
        world_text = (
            w_path.read_text(encoding="utf-8")
            if w_path.is_file()
            else json.dumps(public, indent=2, sort_keys=True) + "\n"
        )
        schedule_text = (
            s_path.read_text(encoding="utf-8")
            if s_path.is_file()
            else json.dumps(public.get("activities", []), indent=2, sort_keys=True) + "\n"
        )
        return {world_doc: world_text, schedule_doc: schedule_text}
    world_text = json.dumps(public, indent=2, sort_keys=True) + "\n"
    schedule_text = json.dumps(public.get("activities", []), indent=2, sort_keys=True) + "\n"
    return {world_doc: world_text, schedule_doc: schedule_text}


def publish_documents(world_data: dict[str, Any], root: Path) -> dict[str, str]:
    """Return project document texts without mutating existing tracked input files on disk."""
    texts = document_texts(world_data, root=root)
    for relative, text in texts.items():
        path = root / relative
        if not path.is_file():
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
    return texts


def _object_slice(document: str, marker: str) -> str | None:
    """Extract a balanced JSON object slice containing marker."""
    index = document.find(marker)
    if index < 0:
        return None
    start = document.rfind("{", 0, index)
    if start < 0:
        return None
    depth = 0
    in_string = False
    escape = False
    for pos in range(start, len(document)):
        ch = document[pos]
        if escape:
            escape = False
            continue
        if ch == "\\" and in_string:
            escape = True
            continue
        if ch == '"':
            in_string = not in_string
            continue
        if in_string:
            continue
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                snippet = document[start : pos + 1]
                return snippet if snippet in document else None
    return None


def _load_schedule(world_data: dict[str, Any]) -> Schedule:
    schedule = Schedule()
    for activity in public_world(world_data).get("activities", []):
        schedule.add_activity(
            Activity(
                activity_id=activity["activity_id"],
                name=activity["name"],
                duration_days=activity["duration_days"],
                predecessors=tuple(activity.get("predecessors", [])),
            )
        )
    return schedule


def reply_quotes_from_events(events: list[Any]) -> dict[str, str]:
    """Keep the latest verified confirmed_date quote stored on a vendor-reply event."""
    quotes: dict[str, str] = {}
    for event in events:
        if getattr(event, "type", None) != "vendor_reply_received":
            continue
        body = json.loads(event.payload_json)
        verification = body.get("verification") or {}
        if not verification.get("verified", False):
            continue
        if body.get("classification") != "confirmed_date" or body.get("extracted_date") is None:
            continue
        quote = body.get("quote") or ""
        item_id = body.get("item_id")
        if item_id and quote and quote in event.payload_json:
            quotes[item_id] = quote
    return quotes


def build_risk_report(
    world_data: dict[str, Any],
    items: dict[str, dict[str, Any]],
    current_day: int,
    reply_quotes: dict[str, str],
    *,
    root: Path | None = None,
    inferred_confidence: float = INFERRED_CONFIDENCE,
) -> tuple[list[dict[str, Any]], list[Finding]]:
    """Rank schedule risk and verify quotes against immutable project files."""
    texts = document_texts(world_data, root=root)
    world_doc, schedule_doc = source_paths(world_data)
    schedule = _load_schedule(world_data)
    cpm = schedule.calculate_cpm()
    downstream_counts = compute_downstream_counts(schedule)
    rows = []
    for item_id, item in items.items():
        committed = item.get("current_committed_day")
        activity_id = item.get("activity_id", "")
        rows.append(
            {
                "item_id": item_id,
                "item_type": item.get("item_type", ""),
                "vendor": item.get("vendor", ""),
                "activity_id": activity_id,
                "due_day": item.get("due_day", 0),
                "current_committed_day": committed,
                "status": item.get("status", "pending"),
                "chase_count": item.get("chase_count", 0),
                "unanswered_chases": item.get("unanswered_chases", 0),
                "float": cpm[activity_id].total_float if activity_id in cpm else 0,
            }
        )

    missing_links = find_missing_activity_items(rows, cpm)
    ranked = [
        item
        for item in rank_items_by_risk(rows, cpm, current_day, downstream_counts=downstream_counts)
        if item.risk_classification in ("high", "medium")
    ][:10]

    payload: list[dict[str, Any]] = []
    findings: list[Finding] = []
    for index, item in enumerate(ranked, start=1):
        record = {
            "rank": index,
            "item_id": item.item_id,
            "item_type": item.item_type,
            "vendor": item.vendor,
            "activity_id": item.activity_id,
            "expected_slip": item.expected_slip,
            "available_float": item.available_float,
            "risk_classification": item.risk_classification,
            "risk_score": item.risk_score,
            "features": item.features,
            "feature_contributions": item.feature_contributions,
            "reason": item.reason,
            "evidence": item.evidence,
        }
        evidence: list[Evidence] = []
        item_quote = _object_slice(texts[world_doc], f'"item_id": "{item.item_id}"')
        item_verified = False
        if item_quote is not None:
            item_verified = verify_quote(item_quote, texts[world_doc]).verified
            if item_verified:
                evidence.append(Evidence(doc=world_doc, page=0, quote=item_quote))

        activity_quote = _object_slice(texts[schedule_doc], f'"activity_id": "{item.activity_id}"')
        act_verified = False
        if activity_quote is not None:
            act_verified = verify_quote(activity_quote, texts[schedule_doc]).verified
            if act_verified:
                evidence.append(Evidence(doc=schedule_doc, page=0, quote=activity_quote))

        reply = reply_quotes.get(item.item_id)
        if reply:
            evidence.append(
                Evidence(doc=f"event-log/vendor_reply/{item.item_id}", page=0, quote=reply)
            )
            confidence = 1.0
            basis = "The vendor reply states the date."
        else:
            confidence = inferred_confidence
            basis = "No vendor date is on file. Slip is inferred from the due date and the current day."

        verified = item_verified and act_verified
        record["source_verified"] = verified
        record["confidence"] = confidence if verified else 0.0
        record["basis"] = basis
        payload.append(record)
        if not verified:
            continue
        findings.append(
            Finding(
                id=f"risk-{item.item_id}",
                claim=(
                    f"{item.item_id} ({item.vendor}) is {item.risk_classification} risk: "
                    f"slip {item.expected_slip}d against {item.available_float}d float "
                    f"on {item.activity_id}. {item.reason} {basis}"
                ),
                evidence=evidence,
                confidence=confidence,
                verified=True,
            )
        )

    for orphan in missing_links:
        payload.append(
            {
                "rank": len(payload) + 1,
                "item_id": orphan["item_id"],
                "item_type": orphan["item_type"],
                "vendor": orphan["vendor"],
                "activity_id": orphan["activity_id"],
                "expected_slip": 0,
                "available_float": 0,
                "risk_classification": "high",
                "reason": f"Missing schedule activity '{orphan['activity_id']}'",
                "evidence": {},
                "source_verified": False,
                "confidence": 0.0,
                "basis": "Referenced activity is missing from schedule.json.",
            }
        )

    return payload, findings


def build_pm_digest(
    *,
    job_id: str,
    job_type: str,
    current_day: int,
    world_data: dict[str, Any],
    items: dict[str, dict[str, Any]],
    pending_approvals: list[dict[str, Any]],
    escalations: list[dict[str, Any]],
    risk_top_10: list[dict[str, Any]],
) -> dict[str, Any]:
    """Build a human-readable executive summary for project managers."""
    schedule = _load_schedule(world_data)
    base_dur, delayed_dur = compute_cascade_project_delay(list(items.values()), schedule, current_day)
    high_risk = [row for row in risk_top_10 if row.get("risk_classification") == "high"]
    return {
        "job_id": job_id,
        "job_type": job_type,
        "simulated_day": current_day,
        "baseline_project_duration_days": base_dur,
        "projected_project_duration_days": delayed_dur,
        "projected_delay_days": max(0, delayed_dur - base_dur),
        "total_items": len(items),
        "high_risk_count": len(high_risk),
        "pending_approvals_count": len(pending_approvals),
        "open_escalations_count": len(escalations),
        "summary_text": (
            f"Day {current_day} ({job_type}): {len(high_risk)} high-risk items, "
            f"projected completion {delayed_dur}d (baseline {base_dur}d, +{max(0, delayed_dur - base_dur)}d), "
            f"{len(pending_approvals)} awaiting sign-off, {len(escalations)} escalations."
        ),
    }
