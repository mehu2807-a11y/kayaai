"""Cite every schedule-risk claim back to the synthetic project files."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from engine.envelope import Evidence, Finding
from engine.risk import Activity, Schedule, rank_items_by_risk

WORLD_DOC = "sample_data/world.json"
SCHEDULE_DOC = "sample_data/schedule.json"
POLICY_MODEL = "deterministic-policy-v1"


def public_world(world_data: dict[str, Any]) -> dict[str, Any]:
    """Drop sealed ground truth. The agent must not read the answer key."""
    return {key: value for key, value in world_data.items() if key != "ground_truth"}


def document_texts(world_data: dict[str, Any]) -> dict[str, str]:
    public = public_world(world_data)
    world_text = json.dumps(public, indent=2, sort_keys=True) + "\n"
    schedule_text = json.dumps(public.get("activities", []), indent=2, sort_keys=True) + "\n"
    return {WORLD_DOC: world_text, SCHEDULE_DOC: schedule_text}


def publish_documents(world_data: dict[str, Any], root: Path) -> dict[str, str]:
    """Write the public project files the findings quote."""
    texts = document_texts(world_data)
    for relative, text in texts.items():
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return texts


def _object_slice(document: str, marker: str) -> str | None:
    index = document.find(marker)
    if index < 0:
        return None
    start = document.rfind("{", 0, index)
    end = document.find("}", index)
    if start < 0 or end < 0:
        return None
    snippet = document[start : end + 1]
    if snippet not in document:
        return None
    return snippet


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


def build_risk_report(
    world_data: dict[str, Any],
    items: dict[str, dict[str, Any]],
    current_day: int,
    reply_quotes: dict[str, str],
) -> tuple[list[dict[str, Any]], list[Finding]]:
    """Rank schedule risk and attach a quote that exists in the project files."""
    texts = document_texts(world_data)
    schedule = _load_schedule(world_data)
    cpm = schedule.calculate_cpm()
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
                "float": cpm[activity_id].total_float if activity_id in cpm else 0,
            }
        )
    ranked = [
        item
        for item in rank_items_by_risk(rows, cpm, current_day)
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
            "reason": item.reason,
            "evidence": item.evidence,
        }
        evidence: list[Evidence] = []
        item_quote = _object_slice(texts[WORLD_DOC], f'"item_id": "{item.item_id}"')
        if item_quote is not None:
            evidence.append(Evidence(doc=WORLD_DOC, page=0, quote=item_quote))
        activity_quote = _object_slice(texts[SCHEDULE_DOC], f'"activity_id": "{item.activity_id}"')
        if activity_quote is not None:
            evidence.append(Evidence(doc=SCHEDULE_DOC, page=0, quote=activity_quote))
        reply = reply_quotes.get(item.item_id)
        if reply:
            evidence.append(
                Evidence(
                    doc=f"event-log/vendor_reply/{item.item_id}",
                    page=0,
                    quote=reply,
                )
            )
        verified = item_quote is not None and activity_quote is not None
        record["source_verified"] = verified
        payload.append(record)
        if not verified:
            continue
        findings.append(
            Finding(
                id=f"risk-{item.item_id}",
                claim=(
                    f"{item.item_id} ({item.vendor}) is {item.risk_classification} risk: "
                    f"slip {item.expected_slip}d against {item.available_float}d float "
                    f"on {item.activity_id}. {item.reason}"
                ),
                evidence=evidence,
                confidence=1.0,
                verified=True,
            )
        )
    return payload, findings


def reply_quotes_from_events(events: list[Any]) -> dict[str, str]:
    """Keep the latest quote that was stored on a vendor-reply event."""
    quotes: dict[str, str] = {}
    for event in events:
        if getattr(event, "type", None) != "vendor_reply_received":
            continue
        body = json.loads(event.payload_json)
        quote = body.get("quote") or ""
        item_id = body.get("item_id")
        if item_id and quote and quote in event.payload_json:
            quotes[item_id] = quote
    return quotes
