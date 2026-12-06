"""
FastMCP server exposing the five required tools.

All tools return the standard MCP response envelope.
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

from fastmcp import FastMCP

from engine.events import Event, EventStore, make_idem_key
from engine.envelope import MCPResponse, make_deterministic_response
from engine.clock import SimulatedClock
from engine.projections import JobProjection, OutboxProjection
from engine.policy import (
    get_items_eligible_for_chase,
    evaluate_chase_policy,
    check_escalation_required,
    get_item_state,
    LATENESS_THRESHOLD_DAYS,
    CHASE_COOLDOWN_DAYS,
    MAX_UNANSWERED_CHASES,
)
from engine.risk import Schedule, Activity, rank_items_by_risk, get_top_10_risk_items, CPMResult
from engine.outbox import Outbox, MockServer
from engine.approval import ApprovalGate, ApprovalStatus
from engine.reader import classify_vendor_reply, draft_chase_email, get_llm_client
from engine.report import (
    POLICY_MODEL,
    build_risk_report,
    publish_documents,
    reply_quotes_from_events,
)
from data_gen.mock_mail import MockMailServer
from data_gen.make_world import load_public_project
from engine.intake import job_is_expediting
from data_gen.vendors import Vendor, VendorBehavior, VendorSimulator
from engine.config import get_settings

# Global state per job
_job_stores: dict[str, dict] = {}
_job_counter: int = 0  # Deterministic counter for job IDs


def _get_next_job_id() -> str:
    """Generate deterministic job ID using counter."""
    global _job_counter
    _job_counter += 1
    return f"job-{_job_counter:06d}"


def _load_job_project(event_store: EventStore, job_id: str) -> dict:
    """Reload the project directory recorded on the job. Never opens ground truth."""
    project_dir = "sample_data"
    for event in event_store.get_all_events(job_id):
        if event.type == "job_created":
            payload = json.loads(event.payload_json)
            project_dir = payload.get("project_dir", project_dir)
            break
    world = load_public_project(project_dir, _project_root())
    if world is None:
        raise FileNotFoundError(project_dir)
    return world


def get_job_context(job_id: str, world_data: dict | None = None) -> dict[str, Any]:
    """Get or create job context (event store, projections, etc.)."""
    if job_id not in _job_stores:
        db_path = Path(get_settings().database_path).parent / f"{job_id}.db"
        event_store = EventStore(db_path)
        clock = SimulatedClock(event_store, job_id)
        job_projection = JobProjection("job", job_id, event_store)
        outbox_projection = OutboxProjection("outbox", job_id, event_store)

        # Verify projections on load
        job_projection.verify_and_rebuild_if_needed()
        outbox_projection.verify_and_rebuild_if_needed()

        mail_server = MockMailServer()
        outbox = Outbox(event_store, mail_server)

        # Reconcile on startup
        outbox.reconcile_on_startup(job_id)

        settings = get_settings()
        approval_gate = ApprovalGate(event_store, auto_approve_in_tests=settings.auto_approve_in_tests)
        use_fake = settings.use_fake_llm or not settings.api_key
        llm_client = get_llm_client(use_fake=use_fake)

        # Initialize vendor simulator from the project file for this job.
        if world_data is None:
            world_data = _load_job_project(event_store, job_id)
        vendor_sim = VendorSimulator(seed=int(world_data.get("seed", 42)))
        for vendor_data in world_data.get("vendors", []):
            vendor = Vendor(
                vendor_id=vendor_data["vendor_id"],
                name=vendor_data["name"],
                email=vendor_data["email"],
                behavior=VendorBehavior(vendor_data["behavior"]),
                reply_delay_days=vendor_data.get("reply_delay_days", 0)
            )
            vendor_sim.add_vendor(vendor)

        # Reconstruct vendor simulator from chase events
        job_projection.rebuild()
        state = job_projection.state
        for item_id, item_data in state.items.items():
            chase_count = item_data.get("chase_count", 0)
            if chase_count > 0:
                vendor_id = item_data.get("vendor_id")
                if vendor_id:
                    # Record chases at their original days
                    for i in range(chase_count):
                        chase_day = item_data.get("last_chase_day")
                        if chase_day is not None:
                            vendor_sim.record_chase(vendor_id, item_id, chase_day)
                            break  # Only need to record the last chase day for reply generation

        _job_stores[job_id] = {
            "event_store": event_store,
            "clock": clock,
            "job_projection": job_projection,
            "outbox_projection": outbox_projection,
            "mail_server": mail_server,
            "outbox": outbox,
            "approval_gate": approval_gate,
            "llm_client": llm_client,
            "vendor_sim": vendor_sim,
            "world_data": world_data,
        }

    return _job_stores[job_id]


def load_schedule(world_data: dict) -> Schedule:
    """Load schedule from world data."""
    schedule = Schedule()
    for act_data in world_data.get("activities", []):
        schedule.add_activity(Activity(
            activity_id=act_data["activity_id"],
            name=act_data["name"],
            duration_days=act_data["duration_days"],
            predecessors=tuple(act_data.get("predecessors", [])),
        ))
    return schedule


def _project_root() -> Path:
    return Path(__file__).resolve().parents[1]


def _approval_maps(event_store: EventStore, job_id: str) -> tuple[dict, dict, set[str]]:
    requested: dict[str, dict] = {}
    decided: dict[str, str] = {}
    sent: set[str] = set()
    for event in event_store.get_all_events(job_id):
        payload = json.loads(event.payload_json)
        if event.type == "approval_requested":
            payload["_ts_sim"] = event.ts_sim
            requested[payload["approval_id"]] = payload
        elif event.type == "approval_decided":
            decided[payload["approval_id"]] = payload.get("decision", "")
        elif event.type in ("outbox_intent", "chase_sent") and payload.get("approval_id"):
            sent.add(payload["approval_id"])
    return requested, decided, sent


def _latest_email_approval(requested: dict, item_id: str) -> dict | None:
    match = None
    for payload in requested.values():
        body = payload.get("payload") or {}
        if payload.get("action_type") == "send_email" and body.get("item_id") == item_id:
            match = payload
    return match


def _pending_view(payload: dict) -> dict:
    body = payload.get("payload") or {}
    return {
        "approval_id": payload.get("approval_id"),
        "item_id": body.get("item_id"),
        "vendor": body.get("vendor"),
        "vendor_email": payload.get("target"),
        "days_late": body.get("days_late"),
        "action_type": payload.get("action_type"),
    }


def _dispatch_chase(ctx: dict, job_id: str, approval_payload: dict, ts_sim: int) -> bool:
    """Send one approved chase. A second call for the same approval does nothing."""
    approval_id = approval_payload["approval_id"]
    event_store = ctx["event_store"]
    _, _, sent = _approval_maps(event_store, job_id)
    if approval_id in sent:
        return False

    body = approval_payload.get("payload") or {}
    item_id = body["item_id"]
    vendor_email = approval_payload.get("target")
    draft, _ = draft_chase_email(
        {
            "item_id": item_id,
            "vendor": body.get("vendor"),
            "vendor_email": vendor_email,
            "days_late": body.get("days_late"),
            "item_type": body.get("item_type"),
        },
        ctx["llm_client"],
    )
    ctx["outbox"].execute_action(
        job_id=job_id,
        action_type="send_email",
        target=vendor_email,
        payload={"subject": draft.subject, "body": draft.body, "approval_id": approval_id},
        ts_sim=ts_sim,
        approval_id=approval_id,
    )
    event_store.append(
        Event(
            seq=0,
            ts_sim=ts_sim,
            job_id=job_id,
            type="chase_sent",
            payload_json=json.dumps(
                {
                    "approval_id": approval_id,
                    "item_id": item_id,
                    "vendor": body.get("vendor"),
                    "days_late": body.get("days_late"),
                    "chase_number": body.get("chase_number"),
                },
                sort_keys=True,
            ),
            idem_key=f"chase-{approval_id}",
        )
    )
    vendor_id = body.get("vendor_id") or body.get("vendor")
    if vendor_id:
        ctx["vendor_sim"].record_chase(vendor_id, item_id, ts_sim // 24)
    return True


def _finish(
    result: dict,
    findings: list | None = None,
    needs_human: bool = False,
    needs_human_reason: str | None = None,
    confidence: float = 1.0,
    started: float | None = None,
) -> dict:
    latency_ms = 0 if started is None else int((time.perf_counter() - started) * 1000)
    verified = [finding for finding in (findings or []) if finding.verified]
    if findings and len(verified) != len(findings):
        confidence = 0.0
        needs_human = True
        needs_human_reason = needs_human_reason or "A finding could not be quoted from the project files."
    return make_deterministic_response(
        result,
        confidence=confidence,
        findings=verified,
        needs_human=needs_human,
        needs_human_reason=needs_human_reason,
        model=POLICY_MODEL,
        latency_ms=latency_ms,
    ).model_dump_envelope()


# Initialize FastMCP
mcp = FastMCP("Unattended Week Engine")


@mcp.tool
def start_job(job_text: str, project_dir: str = "sample_data") -> dict:
    """
    Accept a natural-language expediting job and a project directory.
    The directory must contain world.json. ground_truth.json is not read.
    A job that is not a submittal or purchase-order chase is refused.
    """
    started = time.perf_counter()
    if not job_is_expediting(job_text):
        return _finish(
            {
                "status": "refused",
                "job_text": job_text,
                "message": (
                    "This agent chases late submittals and purchase orders. "
                    "This request is not that job."
                ),
            },
            confidence=0.0,
            needs_human=True,
            needs_human_reason="The request is not a submittal or purchase-order chase.",
            started=started,
        )

    world_data = load_public_project(project_dir, _project_root())
    if world_data is None:
        return _finish(
            {
                "status": "refused",
                "project_dir": project_dir,
                "message": "No usable world.json was found in the project directory.",
            },
            confidence=0.0,
            needs_human=True,
            needs_human_reason="The project file is missing or incomplete.",
            started=started,
        )

    job_id = _get_next_job_id()
    ctx = get_job_context(job_id, world_data)
    event_store = ctx["event_store"]
    clock = ctx["clock"]

    # Initialize clock at day 0
    clock.set_time(0, 0)

    # Create job event
    event = Event(
        seq=0,
        ts_sim=0,
        job_id=job_id,
        type="job_created",
        payload_json=json.dumps(
            {"job_text": job_text, "project_dir": world_data["_project_dir"]},
            sort_keys=True,
        ),
        idem_key=None
    )
    event_store.append(event)

    # Cite the files for this project. Ground truth is not written or read.
    world_data = ctx["world_data"]
    publish_documents(world_data, _project_root())

    # Add items from world
    for item_data in world_data.get("items", []):
        event = Event(
            seq=0,
            ts_sim=0,
            job_id=job_id,
            type="item_added",
            payload_json=json.dumps({
                "item_id": item_data["item_id"],
                "item_type": item_data["item_type"],
                "vendor": item_data["vendor"],
                "vendor_id": item_data["vendor_id"],
                "vendor_email": item_data["vendor_email"],
                "activity_id": item_data["activity_id"],
                "due_day": item_data["due_day"],
            }, sort_keys=True),
            idem_key=None
        )
        event_store.append(event)

    # Start job
    event = Event(
        seq=0,
        ts_sim=0,
        job_id=job_id,
        type="job_started",
        payload_json=json.dumps({}, sort_keys=True),
        idem_key=None
    )
    event_store.append(event)

    # Save initial state
    job_projection = ctx["job_projection"]
    job_projection.rebuild()
    job_projection.save_checksum()

    return _finish(
        {
            "job_id": job_id,
            "status": "running",
            "items_count": len(world_data.get("items", [])),
            "message": "Job created and started. Use advance_clock to process.",
        },
        started=started,
    )


def _process_vendor_replies(
    ctx: dict,
    job_id: str,
    current_day: int,
    event_store: EventStore,
    results: dict
) -> None:
    """Process vendor replies that have become due."""
    vendor_sim = ctx["vendor_sim"]
    job_projection = ctx["job_projection"]
    llm_client = ctx["llm_client"]

    # Generate new replies for current day
    new_replies = vendor_sim.generate_replies(current_day)

    for reply in new_replies:
        # Classify the reply
        source_doc = f"vendor_reply_{reply.vendor_id}_{reply.item_id}_{reply.reply_day}"
        classified, verification, mcp_resp = classify_vendor_reply(
            reply_text=reply.reply_text,
            source_doc=source_doc,
            context={
                "item_id": reply.item_id,
                "vendor_id": reply.vendor_id,
            },
            llm_client=llm_client
        )

        # Record vendor reply received event
        event = Event(
            seq=0,
            ts_sim=reply.reply_day * 24,
            job_id=job_id,
            type="vendor_reply_received",
            payload_json=json.dumps({
                "item_id": reply.item_id,
                "vendor_id": reply.vendor_id,
                "classification": classified.classification.value,
                "quote": classified.quote,
                "extracted_date": classified.extracted_date,
                "verification": {
                    "verified": verification.verified,
                    "failure_reason": verification.failure_reason
                }
            }, sort_keys=True),
            idem_key=f"reply-{reply.item_id}-{reply.reply_day}"
        )
        event_store.append(event)

        # Update commitment based on classification
        committed_day = None
        if classified.classification.value == "confirmed_date" and classified.extracted_date is not None:
            committed_day = classified.extracted_date
        elif classified.classification.value == "tentative" and reply.vendor_id:
            # Vague - no commitment change
            pass

        if committed_day is not None:
            event = Event(
                seq=0,
                ts_sim=reply.reply_day * 24,
                job_id=job_id,
                type="commitment_changed",
                payload_json=json.dumps({
                    "item_id": reply.item_id,
                    "committed_day": committed_day
                }, sort_keys=True),
                idem_key=None
            )
            event_store.append(event)

        # If verified, mark item status
        if verification.verified:
            if classified.classification.value == "confirmed_date":
                event = Event(
                    seq=0,
                    ts_sim=reply.reply_day * 24,
                    job_id=job_id,
                    type="item_status_changed",
                    payload_json=json.dumps({
                        "item_id": reply.item_id,
                        "new_status": "confirmed"
                    }, sort_keys=True),
                    idem_key=None
                )
                event_store.append(event)

        results["replies_processed"] += 1


@mcp.tool
def advance_clock(job_id: str, days: int) -> dict:
    started = time.perf_counter()
    """
    Advance simulated time. Append clock advancement event.
    Process due scheduler events. Process eligible chase decisions.
    Deliver vendor replies that have become due. Replan when new replies arrive.
    Return updated state summary.
    """
    ctx = get_job_context(job_id)
    event_store = ctx["event_store"]
    clock = ctx["clock"]
    job_projection = ctx["job_projection"]
    approval_gate = ctx["approval_gate"]
    world_data = ctx["world_data"]

    # Advance clock
    new_state = clock.advance(days=days)
    current_day = new_state.current_day

    # Rebuild job state
    job_projection.rebuild()
    state = job_projection.state

    results = {
        "current_day": current_day,
        "chases_sent": 0,
        "escalations_created": 0,
        "replies_processed": 0,
        "emails_sent": 0,
    }

    # First: Record chases sent so vendor simulator knows when to reply
    # Get eligible items for chase
    eligible = get_items_eligible_for_chase(event_store, job_id, current_day)

    requested, decided, _sent = _approval_maps(event_store, job_id)
    pending: list[dict] = []

    # Process eligible chases. An open or rejected approval is not asked again.
    for item_state, decision in eligible:
        # Check escalation
        needs_esc, esc_reason = check_escalation_required(item_state)
        if needs_esc:
            # Create escalation event
            event = Event(
                seq=0,
                ts_sim=current_day * 24,
                job_id=job_id,
                type="escalation_created",
                payload_json=json.dumps({
                    "item_id": item_state.item_id,
                    "reason": esc_reason,
                    "chase_count": item_state.chase_count
                }, sort_keys=True),
                idem_key=f"esc-{item_state.item_id}-{current_day}"
            )
            event_store.append(event)
            results["escalations_created"] += 1
            continue

        existing = _latest_email_approval(requested, item_state.item_id)
        if existing is not None:
            approval_id = existing["approval_id"]
            decision_status = decided.get(approval_id)
            if decision_status is None:
                pending.append(_pending_view(existing))
                continue
            if decision_status == "rejected":
                continue
            if _dispatch_chase(ctx, job_id, existing, current_day * 24):
                results["chases_sent"] += 1
                results["emails_sent"] += 1
            continue

        # Get vendor email from item data
        item_data = state.items.get(item_state.item_id, {})
        vendor_email = item_data.get("vendor_email", f"{item_state.vendor}@example.com")
        approval_body = {
            "item_id": item_state.item_id,
            "days_late": decision.days_late,
            "vendor": item_state.vendor,
            "vendor_id": item_state.vendor_id or item_state.vendor,
            "vendor_email": vendor_email,
            "item_type": item_state.item_type,
            "chase_number": item_state.chase_count + 1,
        }

        # Request approval for send_email
        approval = approval_gate.request_approval(
            job_id=job_id,
            action_type="send_email",
            target=vendor_email,
            payload=approval_body,
            ts_sim=current_day * 24
        )
        approval_event = {
            "approval_id": approval.approval_id,
            "action_type": "send_email",
            "target": vendor_email,
            "payload": approval_body,
        }
        requested[approval.approval_id] = approval_event

        # Check if approved (auto-approved in tests)
        can_exec, _reason = approval_gate.can_execute(approval.approval_id, job_id)
        if not can_exec:
            pending.append(_pending_view(approval_event))
            continue

        if _dispatch_chase(ctx, job_id, approval_event, current_day * 24):
            results["chases_sent"] += 1
            results["emails_sent"] += 1

    # Second: Process vendor replies that have become due
    _process_vendor_replies(ctx, job_id, current_day, event_store, results)

    # Rebuild and save checksum
    job_projection.rebuild()
    job_projection.save_checksum()

    # Get updated state
    updated_state = job_projection.state

    quotes = reply_quotes_from_events(event_store.get_all_events(job_id))
    risk_top_10, findings = build_risk_report(
        world_data, updated_state.items, current_day, quotes
    )
    needs_human = len(pending) > 0
    reason = None
    confidence = min((finding.confidence for finding in findings), default=1.0)
    if needs_human:
        reason = f"{len(pending)} chase emails are ready and have not been sent."
    if any(not row.get("source_verified") for row in risk_top_10):
        needs_human = True
        confidence = 0.0
        reason = "A risk line could not be quoted from the project files."

    return _finish(
        {
            "job_id": job_id,
            "current_day": current_day,
            "actions": results,
            "items": updated_state.items,
            "pending_approvals": pending,
            "risk_top_10": risk_top_10,
        },
        findings=findings,
        needs_human=needs_human,
        needs_human_reason=reason,
        confidence=confidence,
        started=started,
    )


@mcp.tool
def get_state(job_id: str) -> dict:
    """Return the current reconstructed job state."""
    started = time.perf_counter()
    ctx = get_job_context(job_id)
    job_projection = ctx["job_projection"]
    clock = ctx["clock"]
    event_store = ctx["event_store"]

    job_projection.verify_and_rebuild_if_needed()
    state = job_projection.state
    requested, decided, _sent = _approval_maps(event_store, job_id)
    pending = [
        _pending_view(payload)
        for approval_id, payload in requested.items()
        if decided.get(approval_id) is None and payload.get("action_type") == "send_email"
    ]

    return _finish(
        {
            "job_id": job_id,
            "status": state.status,
            "current_day": state.current_day,
            "items": state.items,
            "pending_approvals": pending,
            "ts_sim": clock.ts_sim,
        },
        needs_human=len(pending) > 0,
        needs_human_reason=(
            f"{len(pending)} chase emails are ready and have not been sent." if pending else None
        ),
        started=started,
    )


@mcp.tool
def get_log(job_id: str) -> dict:
    """Return the append-only event history for the job in sequence order."""
    started = time.perf_counter()
    ctx = get_job_context(job_id)
    event_store = ctx["event_store"]

    events = event_store.get_all_events(job_id)

    return _finish(
        {
            "job_id": job_id,
            "events": [
                {
                    "seq": e.seq,
                    "ts_sim": e.ts_sim,
                    "type": e.type,
                    "payload": json.loads(e.payload_json),
                    "idem_key": e.idem_key,
                }
                for e in events
            ],
        },
        started=started,
    )


@mcp.tool
def approve_action(approval_id: str, decision: str) -> dict:
    """
    Accept an explicit human decision.
    Record approval or rejection as an event.
    Execute the approved action only after the approval record is confirmed.
    Never allow rejected or pending actions to execute.
    A repeated approval does not send a second email.
    """
    started = time.perf_counter()
    normalized = decision.strip().lower()
    if normalized not in ("approved", "rejected"):
        return _finish(
            {
                "approval_id": approval_id,
                "status": "invalid",
                "message": "Decision must be approved or rejected.",
            },
            confidence=0.0,
            needs_human=True,
            needs_human_reason="The decision was not approved or rejected.",
            started=started,
        )

    for job_id, ctx in _job_stores.items():
        event_store = ctx["event_store"]
        approval_gate = ctx["approval_gate"]
        requested, decided, sent = _approval_maps(event_store, job_id)
        payload = requested.get(approval_id)
        if payload is None:
            continue

        already = decided.get(approval_id)
        if already is None:
            approval_gate.decide(
                approval_id=approval_id,
                job_id=job_id,
                decision=normalized,
                decided_by="human",
                ts_sim=payload.get("_ts_sim", 0),
            )
            already = normalized

        sent_now = False
        if already == "approved":
            sent_now = _dispatch_chase(ctx, job_id, payload, payload.get("_ts_sim", 0))

        if already == "approved":
            message = "Chase email sent." if sent_now else "Already sent. No second email."
            status = "approved"
        else:
            message = "Rejected. The email will not be sent."
            status = "rejected"

        return _finish(
            {
                "approval_id": approval_id,
                "job_id": job_id,
                "decision": already,
                "status": status,
                "email_sent": sent_now or approval_id in sent,
                "message": message,
            },
            started=started,
        )

    return _finish(
        {
            "approval_id": approval_id,
            "status": "not_found",
            "message": "Approval record not found",
        },
        confidence=0.0,
        needs_human=True,
        needs_human_reason="No matching approval is open.",
        started=started,
    )


def main():
    """Run the MCP server."""
    import os
    transport = os.environ.get("MCP_TRANSPORT", "http")
    port = int(os.environ.get("MCP_PORT", "8000"))
    mcp.run(transport=transport, port=port)


if __name__ == "__main__":
    main()