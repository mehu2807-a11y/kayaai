"""
FastMCP server exposing durable construction-expediting, audit, and order tools.

All tools return the standard MCPResponse envelope and write tamper-evident
hash-chained SQLite events plus SignedAuditLog telemetry.
"""

from __future__ import annotations

import json
import re
import time
from pathlib import Path
from typing import Any, Optional

from fastmcp import FastMCP

from data_gen.make_world import load_public_project, validate_project_data
from data_gen.mock_mail import HTTPMockMailClient, MockMailServer, MockMailServerAdapter
from data_gen.vendors import Vendor, VendorBehavior, VendorSimulator
from engine.approval import ApprovalGate
from engine.audit import SignedAuditLog, derive_audit_key, render_audit_view
from engine.clock import SimulatedClock
from engine.config import get_settings
from engine.envelope import make_deterministic_response, make_llm_response
from engine.events import Event, EventStore
from engine.intake import classify_job_intent
from engine.outbox import Outbox
from engine.policy import (
    get_items_eligible_for_chase,
    get_items_requiring_escalation,
)
from engine.policy_bundle import PolicyStore
from engine.projections import JobProjection, OutboxProjection
from engine.reader import classify_vendor_reply, draft_chase_email, get_llm_client
from engine.report import (
    POLICY_MODEL,
    build_pm_digest,
    build_risk_report,
    publish_documents,
    reply_quotes_from_events,
)
from engine.risk import Activity, Schedule, compute_downstream_counts, rank_items_by_risk
from engine.security import SessionSecurityState

_job_stores: dict[str, dict[str, Any]] = {}
_job_counter: int = 0
_JOB_DB_RE = re.compile(r"^job-(\d+)\.db$")


def _db_dir() -> Path:
    db_dir = Path(get_settings().database_path).parent
    db_dir.mkdir(parents=True, exist_ok=True)
    return db_dir


def _get_next_job_id() -> str:
    """Generate deterministic job ID that survives restarts without colliding with existing DB files."""
    global _job_counter
    max_disk = 0
    for path in _db_dir().glob("job-*.db"):
        match = _JOB_DB_RE.match(path.name)
        if match:
            max_disk = max(max_disk, int(match.group(1)))
    _job_counter = max(_job_counter, max_disk) + 1
    return f"job-{_job_counter:06d}"


def _job_exists(job_id: str) -> bool:
    """Verify a job actually exists in memory or on disk without creating a phantom DB."""
    if job_id in _job_stores:
        return True
    db_path = _db_dir() / f"{job_id}.db"
    if not db_path.is_file():
        return False
    store = EventStore(db_path, hmac_key=_audit_key())
    return any(e.type == "job_created" for e in store.get_all_events(job_id))


def _audit_key() -> bytes:
    settings = get_settings()
    strict = bool(settings.is_server_runtime and settings.audit_hmac_key)
    return derive_audit_key(settings.audit_hmac_key, strict=strict)


def _audit_log() -> SignedAuditLog:
    return SignedAuditLog(_db_dir() / "audit.jsonl", key=_audit_key())


def _project_root() -> Path:
    return Path(__file__).resolve().parents[1]


def _load_job_project(event_store: EventStore, job_id: str) -> dict[str, Any]:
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


def _reconcile_chase_events(event_store: EventStore, job_id: str) -> None:
    """Repair missing chase_sent/order_placed events if crash occurred after outbox success."""
    events = event_store.get_all_events(job_id)
    intents_by_key: dict[str, dict[str, Any]] = {}
    succeeded_keys: set[str] = set()
    chased_approvals: set[str] = set()
    requested_by_id: dict[str, dict[str, Any]] = {}

    for ev in events:
        payload = json.loads(ev.payload_json)
        if ev.type == "approval_requested":
            requested_by_id[payload["approval_id"]] = payload
        elif ev.type == "outbox_intent":
            intents_by_key[payload["idem_key"]] = payload
        elif ev.type == "outbox_result" and payload.get("success"):
            succeeded_keys.add(payload["idem_key"])
        elif ev.type == "chase_sent" and payload.get("approval_id"):
            chased_approvals.add(payload["approval_id"])

    for idem_key in succeeded_keys:
        intent = intents_by_key.get(idem_key)
        if not intent:
            continue
        approval_id = intent.get("approval_id")
        if intent.get("action_type") == "send_email" and approval_id and approval_id not in chased_approvals:
            req = requested_by_id.get(approval_id, {})
            body = req.get("payload") or {}
            event_store.append(
                Event(
                    seq=0,
                    ts_sim=req.get("ts_sim", 0),
                    job_id=job_id,
                    type="chase_sent",
                    payload_json=json.dumps(
                        {
                            "approval_id": approval_id,
                            "item_id": body.get("item_id"),
                            "vendor": body.get("vendor"),
                            "days_late": body.get("days_late"),
                            "chase_number": body.get("chase_number"),
                            "recovered": True,
                        },
                        sort_keys=True,
                    ),
                    idem_key=f"chase-{approval_id}",
                )
            )
            chased_approvals.add(approval_id)


def _rebuild_vendor_simulator(
    event_store: EventStore, job_id: str, world_data: dict[str, Any]
) -> VendorSimulator:
    """Reconstruct VendorSimulator from ALL chase_sent and vendor_reply_received events."""
    vendor_sim = VendorSimulator(seed=int(world_data.get("seed", 42)))
    for vendor_data in world_data.get("vendors", []):
        vendor_sim.add_vendor(
            Vendor(
                vendor_id=vendor_data["vendor_id"],
                name=vendor_data["name"],
                email=vendor_data["email"],
                behavior=VendorBehavior(vendor_data["behavior"]),
                reply_delay_days=vendor_data.get("reply_delay_days", 0),
            )
        )

    item_to_vendor: dict[str, str] = {
        it["item_id"]: it["vendor_id"] for it in world_data.get("items", [])
    }
    chase_counts_by_key: dict[tuple[str, str], int] = {}
    reply_counts_by_key: dict[tuple[str, str], int] = {}

    for ev in event_store.get_all_events(job_id):
        payload = json.loads(ev.payload_json)
        if ev.type == "chase_sent":
            item_id = payload.get("item_id")
            vendor_id = payload.get("vendor_id") or item_to_vendor.get(item_id or "")
            if vendor_id and item_id:
                vendor_sim.record_chase(vendor_id, item_id, ev.ts_sim // 24)
                key = (vendor_id, item_id)
                chase_counts_by_key[key] = chase_counts_by_key.get(key, 0) + 1
        elif ev.type == "vendor_reply_received":
            item_id = payload.get("item_id")
            vendor_id = payload.get("vendor_id") or item_to_vendor.get(item_id or "")
            if vendor_id and item_id:
                key = (vendor_id, item_id)
                idx = reply_counts_by_key.get(key, 0)
                vendor_sim.mark_chase_replied(vendor_id, item_id, idx)
                reply_counts_by_key[key] = idx + 1

    return vendor_sim


def get_job_context(job_id: str, world_data: dict | None = None) -> dict[str, Any]:
    """Get or reconstruct a durable job context from disk."""
    if job_id not in _job_stores:
        settings = get_settings()
        db_path = _db_dir() / f"{job_id}.db"
        hmac_key = _audit_key()
        event_store = EventStore(db_path, hmac_key=hmac_key)
        clock = SimulatedClock(event_store, job_id)
        job_projection = JobProjection("job", job_id, event_store)
        outbox_projection = OutboxProjection("outbox", job_id, event_store)

        # Enforce server runtime guard: AUTO_APPROVE_IN_TESTS cannot silently bypass live server
        auto_approve = False if settings.is_server_runtime else settings.auto_approve_in_tests
        approval_gate = ApprovalGate(event_store, auto_approve_in_tests=auto_approve)

        policy_dir = Path(settings.policy_dir)
        if not policy_dir.is_absolute():
            policy_dir = _project_root() / policy_dir
        policy_store = PolicyStore(policy_dir) if policy_dir.is_dir() else None
        audit_log = _audit_log()
        if policy_store is not None and policy_store.boot_event is not None:
            boot_ev = policy_store.boot_event
            policy_store.boot_event = None
            _record_specialist_audit(
                audit_log,
                job_id=job_id,
                sim_day=0,
                specialist="policy_bundle",
                kind="policy_reload",
                decision=str(boot_ev.get("decision", "ALLOW")),
                reason=str(boot_ev.get("reason", "")),
                latency_ms=int(float(boot_ev.get("latency_ms", 0.0))),
            )

        if settings.mock_mail_mode.lower() == "http":
            mock_gateway = HTTPMockMailClient(
                host=settings.mock_mail_host, port=settings.mock_mail_port
            )
            mail_server = MockMailServer(_db_dir() / "mock_mail.db")
        else:
            mail_server = MockMailServer(_db_dir() / "mock_mail.db")
            mock_gateway = MockMailServerAdapter(mail_server)

        job_projection.verify_and_rebuild_if_needed()
        security_state = SessionSecurityState.from_dict(job_projection.state.security_taint)

        outbox = Outbox(
            event_store,
            mock_gateway,
            approval_gate=approval_gate,
            policy_store=policy_store,
            security_state=security_state,
        )
        outbox.reconcile_on_startup(job_id)
        _reconcile_chase_events(event_store, job_id)

        if world_data is None:
            world_data = _load_job_project(event_store, job_id)
        vendor_sim = _rebuild_vendor_simulator(event_store, job_id, world_data)

        job_projection.rebuild_incremental()
        job_projection.save_checksum()
        outbox_projection.rebuild_incremental()
        outbox_projection.save_checksum()

        use_fake = settings.use_fake_llm or not settings.api_key
        llm_client = get_llm_client(use_fake=use_fake)

        schedule_obj = load_schedule(world_data)
        cpm_map = schedule_obj.calculate_cpm()
        downstream_map = compute_downstream_counts(schedule_obj)

        _job_stores[job_id] = {
            "event_store": event_store,
            "clock": clock,
            "job_projection": job_projection,
            "outbox_projection": outbox_projection,
            "mail_server": mail_server,
            "mock_gateway": mock_gateway,
            "outbox": outbox,
            "approval_gate": approval_gate,
            "policy_store": policy_store,
            "security_state": security_state,
            "llm_client": llm_client,
            "vendor_sim": vendor_sim,
            "world_data": world_data,
            "_schedule_cache": (schedule_obj, cpm_map, downstream_map),
            "audit_log": audit_log,
        }

    return _job_stores[job_id]


def load_schedule(world_data: dict) -> Schedule:
    """Load schedule from world data."""
    schedule = Schedule()
    for act_data in world_data.get("activities", []):
        schedule.add_activity(
            Activity(
                activity_id=act_data["activity_id"],
                name=act_data["name"],
                duration_days=act_data["duration_days"],
                predecessors=tuple(act_data.get("predecessors", [])),
            )
        )
    return schedule


def _approval_maps(
    event_store: EventStore,
    job_id: str,
    *,
    events: list[Event] | None = None,
) -> tuple[dict, dict, set[str]]:
    requested: dict[str, dict] = {}
    decided: dict[str, str] = {}
    sent: set[str] = set()
    succeeded_intents: set[str] = set()
    intent_to_approval: dict[str, str] = {}

    relevant = ("approval_requested", "approval_decided", "outbox_intent", "outbox_result", "chase_sent", "order_placed")
    source_events = events if events is not None else event_store.get_all_events(job_id)
    for event in source_events:
        if event.type not in relevant:
            continue
        payload = json.loads(event.payload_json)
        if event.type == "approval_requested":
            payload["_ts_sim"] = event.ts_sim
            requested[payload["approval_id"]] = payload
        elif event.type == "approval_decided":
            if payload["approval_id"] not in decided:
                decided[payload["approval_id"]] = payload.get("decision", "")
        elif event.type == "outbox_intent" and payload.get("approval_id"):
            intent_to_approval[payload["idem_key"]] = payload["approval_id"]
        elif event.type == "outbox_result" and payload.get("success"):
            succeeded_intents.add(payload["idem_key"])
        elif event.type in ("chase_sent", "order_placed") and payload.get("approval_id"):
            sent.add(payload["approval_id"])

    for idem_key in succeeded_intents:
        appr = intent_to_approval.get(idem_key)
        if appr:
            sent.add(appr)
    return requested, decided, sent


def _matching_email_approval(
    requested: dict[str, dict], item_id: str, chase_number: int
) -> dict | None:
    """Match an email approval specific to (item_id, chase_number) so follow-ups don't collide."""
    for payload in reversed(list(requested.values())):
        body = payload.get("payload") or {}
        if (
            payload.get("action_type") == "send_email"
            and body.get("item_id") == item_id
            and int(body.get("chase_number", 1)) == chase_number
        ):
            return payload
    return None


def _pending_view(payload: dict) -> dict:
    body = payload.get("payload") or {}
    return {
        "approval_id": payload.get("approval_id"),
        "item_id": body.get("item_id"),
        "vendor": body.get("vendor"),
        "vendor_email": payload.get("target"),
        "days_late": body.get("days_late"),
        "chase_number": body.get("chase_number", 1),
        "action_type": payload.get("action_type"),
        "subject": body.get("subject"),
        "body": body.get("body"),
        "quantity": body.get("quantity"),
    }


def _record_specialist_audit(
    ctx_or_log: Any,
    *,
    job_id: str,
    sim_day: int,
    specialist: str,
    kind: str,
    decision: str,
    reason: str,
    model: str = POLICY_MODEL,
    cost_usd: float = 0.0,
    latency_ms: int = 0,
    extra: dict[str, Any] | None = None,
) -> None:
    log: SignedAuditLog = (
        ctx_or_log["audit_log"] if isinstance(ctx_or_log, dict) else ctx_or_log
    )
    record: dict[str, Any] = {
        "job_id": job_id,
        "sim_day": sim_day,
        "specialist": specialist,
        "kind": kind,
        "decision": decision,
        "reason": reason,
        "model": model,
        "cost_usd": cost_usd,
        "latency_ms": latency_ms,
    }
    if extra:
        record.update(extra)
    log.append(record)


def _dispatch_action(
    ctx: dict, job_id: str, approval_payload: dict, ts_sim: int
) -> tuple[bool, Optional[str]]:
    """Execute one approved irreversible action via Outbox. Never skips failure silently."""
    approval_id = approval_payload["approval_id"]
    action_type = approval_payload.get("action_type", "send_email")
    event_store: EventStore = ctx["event_store"]
    _, _, sent = _approval_maps(event_store, job_id)
    if approval_id in sent:
        return False, None

    body = approval_payload.get("payload") or {}
    item_id = body["item_id"]
    target = str(approval_payload.get("target") or body.get("vendor_email") or "")

    if action_type == "send_email":
        subject = body.get("subject")
        email_body = body.get("body")
        draft_meta = {"model": POLICY_MODEL, "cost_usd": 0.0, "latency_ms": 0}
        if not subject or not email_body:
            draft, draft_resp = draft_chase_email(
                {
                    "item_id": item_id,
                    "vendor": body.get("vendor"),
                    "vendor_email": target,
                    "days_late": body.get("days_late"),
                    "item_type": body.get("item_type"),
                },
                ctx["llm_client"],
            )
            subject = draft.subject
            email_body = draft.body
            draft_meta = {
                "model": draft_resp.model,
                "cost_usd": draft_resp.cost_usd,
                "latency_ms": draft_resp.latency_ms,
            }
            _record_specialist_audit(
                ctx,
                job_id=job_id,
                sim_day=ts_sim // 24,
                specialist="llm_drafter",
                kind="draft_chase_email",
                decision="ALLOW",
                reason=f"Drafted follow-up for {item_id}",
                **draft_meta,
            )

        outbox_res = ctx["outbox"].execute_action(
            job_id=job_id,
            action_type="send_email",
            target=target,
            payload={
                "subject": subject,
                "body": email_body,
                "approval_id": approval_id,
                "item_id": item_id,
            },
            ts_sim=ts_sim,
            approval_id=approval_id,
        )
        _record_specialist_audit(
            ctx,
            job_id=job_id,
            sim_day=ts_sim // 24,
            specialist="outbox",
            kind="send_email",
            decision="ALLOW" if outbox_res.success else "BLOCK",
            reason=outbox_res.error or f"Delivered {outbox_res.result_payload.get('message_id', '')}",
            extra={"item_id": item_id, "approval_id": approval_id, "target": target},
        )
        if not outbox_res.success:
            return False, outbox_res.error or "Outbox execution failed"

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
                        "vendor_id": body.get("vendor_id"),
                        "vendor_email": target,
                        "days_late": body.get("days_late"),
                        "chase_number": body.get("chase_number", 1),
                        "subject": subject,
                        "body": email_body,
                        "message_id": outbox_res.result_payload.get("message_id"),
                    },
                    sort_keys=True,
                ),
                idem_key=f"chase-{approval_id}",
            )
        )
        vendor_id = body.get("vendor_id") or body.get("vendor")
        if vendor_id:
            ctx["vendor_sim"].record_chase(vendor_id, item_id, ts_sim // 24)
        return True, None

    if action_type == "place_order":
        outbox_res = ctx["outbox"].execute_action(
            job_id=job_id,
            action_type="place_order",
            target=target,
            payload={
                "item_id": item_id,
                "quantity": int(body.get("quantity", 1)),
                "notes": str(body.get("notes", "")),
                "approval_id": approval_id,
            },
            ts_sim=ts_sim,
            approval_id=approval_id,
        )
        _record_specialist_audit(
            ctx,
            job_id=job_id,
            sim_day=ts_sim // 24,
            specialist="outbox",
            kind="place_order",
            decision="ALLOW" if outbox_res.success else "BLOCK",
            reason=outbox_res.error or f"Placed order {outbox_res.result_payload.get('order_id', '')}",
            extra={"item_id": item_id, "approval_id": approval_id},
        )
        if not outbox_res.success:
            return False, outbox_res.error or "Order placement failed"

        event_store.append(
            Event(
                seq=0,
                ts_sim=ts_sim,
                job_id=job_id,
                type="order_placed",
                payload_json=json.dumps(
                    {
                        "approval_id": approval_id,
                        "item_id": item_id,
                        "vendor": body.get("vendor"),
                        "quantity": int(body.get("quantity", 1)),
                        "order_id": outbox_res.result_payload.get("order_id"),
                    },
                    sort_keys=True,
                ),
                idem_key=f"order-{approval_id}",
            )
        )
        return True, None

    return False, f"Unsupported action_type '{action_type}'"


def _finish(
    result: dict,
    findings: list | None = None,
    needs_human: bool = False,
    needs_human_reason: str | None = None,
    confidence: float = 1.0,
    model: str = POLICY_MODEL,
    cost_usd: float = 0.0,
    latency_ms: int | None = None,
    started: float | None = None,
) -> dict:
    computed_latency = (
        latency_ms
        if latency_ms is not None
        else (0 if started is None else int((time.perf_counter() - started) * 1000))
    )
    verified = [finding for finding in (findings or []) if finding.verified]
    if findings and len(verified) != len(findings):
        confidence = 0.0
        needs_human = True
        needs_human_reason = needs_human_reason or "A finding could not be quoted from the project files."
    if model == POLICY_MODEL and cost_usd == 0.0:
        return make_deterministic_response(
            result,
            confidence=confidence,
            findings=verified,
            needs_human=needs_human,
            needs_human_reason=needs_human_reason,
            model=model,
            latency_ms=computed_latency,
        ).model_dump_envelope()
    return make_llm_response(
        result=result,
        findings=verified,
        model=model,
        cost_usd=cost_usd,
        latency_ms=computed_latency,
        confidence=confidence,
        needs_human=needs_human,
        needs_human_reason=needs_human_reason,
    ).model_dump_envelope()


mcp = FastMCP("Unattended Week Engine")


@mcp.tool
def start_job(job_text: str, project_dir: str = "sample_data") -> dict:
    """
    Accept a natural-language construction job and project directory.
    Supports procurement expediting, schedule risk audits, order procurement, and RFI tracking.
    Refuses out-of-scope requests or invalid project files with zero side effects.
    """
    started = time.perf_counter()
    intake = classify_job_intent(job_text)
    if not intake.accepted or intake.job_type is None:
        _record_specialist_audit(
            _audit_log(),
            job_id="",
            sim_day=0,
            specialist="intake",
            kind="start_job",
            decision="BLOCK",
            reason=intake.reason,
        )
        return _finish(
            {
                "status": "refused",
                "job_text": job_text,
                "supported_jobs": list(intake.supported_jobs),
                "message": (
                    "This agent chases late submittals and purchase orders, tracks RFIs, "
                    "places approved orders, and audits schedule risk. This request is not that job."
                ),
            },
            confidence=0.0,
            needs_human=True,
            needs_human_reason="The request is not a submittal or purchase-order chase.",
            started=started,
        )

    world_data = load_public_project(project_dir, _project_root())
    if world_data is None:
        _record_specialist_audit(
            _audit_log(),
            job_id="",
            sim_day=0,
            specialist="project_loader",
            kind="start_job",
            decision="BLOCK",
            reason=f"Missing or invalid project_dir: {project_dir}",
        )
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

    validation_errors = validate_project_data(world_data)
    if validation_errors:
        _record_specialist_audit(
            _audit_log(),
            job_id="",
            sim_day=0,
            specialist="schema_validator",
            kind="start_job",
            decision="BLOCK",
            reason="; ".join(validation_errors),
        )
        return _finish(
            {
                "status": "refused",
                "project_dir": project_dir,
                "errors": validation_errors,
                "message": f"Project validation failed: {validation_errors[0]}",
            },
            confidence=0.0,
            needs_human=True,
            needs_human_reason="Project schema or schedule validation failed.",
            started=started,
        )

    job_id = _get_next_job_id()
    ctx = get_job_context(job_id, world_data)
    event_store: EventStore = ctx["event_store"]
    clock: SimulatedClock = ctx["clock"]

    clock.set_time(0, 0)
    publish_documents(ctx["world_data"], _project_root())

    startup_events: list[Event] = [
        Event(
            seq=0,
            ts_sim=0,
            job_id=job_id,
            type="job_created",
            payload_json=json.dumps(
                {
                    "job_text": job_text,
                    "job_type": intake.job_type,
                    "project_dir": world_data["_project_dir"],
                },
                sort_keys=True,
            ),
            idem_key=None,
        )
    ]

    for item_data in ctx["world_data"].get("items", []):
        startup_events.append(
            Event(
                seq=0,
                ts_sim=0,
                job_id=job_id,
                type="item_added",
                payload_json=json.dumps(
                    {
                        "item_id": item_data["item_id"],
                        "item_type": item_data["item_type"],
                        "vendor": item_data["vendor"],
                        "vendor_id": item_data["vendor_id"],
                        "vendor_email": item_data["vendor_email"],
                        "activity_id": item_data["activity_id"],
                        "due_day": item_data["due_day"],
                    },
                    sort_keys=True,
                ),
                idem_key=None,
            )
        )

    startup_events.append(
        Event(
            seq=0,
            ts_sim=0,
            job_id=job_id,
            type="job_started",
            payload_json=json.dumps({"job_type": intake.job_type}, sort_keys=True),
            idem_key=None,
        )
    )
    event_store.append_batch(startup_events)

    ctx["job_projection"].rebuild_incremental()
    ctx["job_projection"].save_checksum()
    ctx["outbox_projection"].rebuild_incremental()
    ctx["outbox_projection"].save_checksum()

    _record_specialist_audit(
        ctx,
        job_id=job_id,
        sim_day=0,
        specialist="intake",
        kind="start_job",
        decision="ALLOW",
        reason=f"Opened {intake.job_type} job with {len(ctx['world_data'].get('items', []))} items.",
    )

    return _finish(
        {
            "job_id": job_id,
            "job_type": intake.job_type,
            "status": "running",
            "items_count": len(ctx["world_data"].get("items", [])),
            "message": "Job created and started. Use advance_clock to process.",
        },
        started=started,
    )


def _process_vendor_replies(
    ctx: dict,
    job_id: str,
    current_day: int,
    event_store: EventStore,
    results: dict,
    telemetry: dict[str, Any],
) -> None:
    """Process due vendor replies with untrusted-input scanning and quote gating."""
    vendor_sim: VendorSimulator = ctx["vendor_sim"]
    job_projection: JobProjection = ctx["job_projection"]
    llm_client = ctx["llm_client"]

    new_replies = vendor_sim.generate_replies(current_day)
    current_items = job_projection.state.items

    for idx, reply in enumerate(new_replies):
        settings = get_settings()
        ctx["security_state"].absorb_untrusted(
            reply.reply_text,
            classification="Confidential",
            threshold=settings.injection_seen_threshold,
        )
        source_doc = f"vendor_reply_{reply.vendor_id}_{reply.item_id}_{reply.reply_day}"
        classified, verification, mcp_resp = classify_vendor_reply(
            reply_text=reply.reply_text,
            source_doc=source_doc,
            context={
                "item_id": reply.item_id,
                "vendor_id": reply.vendor_id,
                "current_day": current_day,
            },
            llm_client=llm_client,
        )
        telemetry["models"].add(mcp_resp.model)
        telemetry["cost_usd"] += mcp_resp.cost_usd
        telemetry["llm_latency_ms"] += mcp_resp.latency_ms

        scan_meta = mcp_resp.result.get("security_scan", {})
        _record_specialist_audit(
            ctx,
            job_id=job_id,
            sim_day=reply.reply_day,
            specialist="llm_classifier",
            kind="classify_vendor_reply",
            decision="STEP_UP" if mcp_resp.needs_human else "ALLOW",
            reason=mcp_resp.needs_human_reason or f"Classified as {classified.classification.value}",
            model=mcp_resp.model,
            cost_usd=mcp_resp.cost_usd,
            latency_ms=mcp_resp.latency_ms,
            extra={"item_id": reply.item_id, "verified": verification.verified},
        )

        # Unique idempotency key supports multiple replies on the same day without colliding
        reply_idem = f"reply-{reply.item_id}-{reply.reply_day}-{idx}"
        if not reply.is_duplicate:
            reply_idem = f"reply-{reply.item_id}-{reply.reply_day}"

        event_store.append(
            Event(
                seq=0,
                ts_sim=reply.reply_day * 24,
                job_id=job_id,
                type="vendor_reply_received",
                payload_json=json.dumps(
                    {
                        "item_id": reply.item_id,
                        "vendor_id": reply.vendor_id,
                        "reply_text": reply.reply_text,
                        "classification": classified.classification.value,
                        "quote": classified.quote,
                        "extracted_date": classified.extracted_date,
                        "verification": {
                            "verified": verification.verified,
                            "failure_reason": verification.failure_reason,
                        },
                        "security_scan": scan_meta,
                    },
                    sort_keys=True,
                ),
                idem_key=reply_idem,
            )
        )

        # Check for contradiction against prior confirmed status
        prior_status = (current_items.get(reply.item_id) or {}).get("status")
        if (
            prior_status == "confirmed"
            and classified.classification.value in ("tentative", "refusal")
        ):
            telemetry["needs_human_reasons"].append(
                f"Item {reply.item_id} contradicted prior confirmation with {classified.classification.value}"
            )
            event_store.append(
                Event(
                    seq=0,
                    ts_sim=reply.reply_day * 24,
                    job_id=job_id,
                    type="escalation_created",
                    payload_json=json.dumps(
                        {
                            "item_id": reply.item_id,
                            "reason": "Vendor walked back previously confirmed date",
                        },
                        sort_keys=True,
                    ),
                    idem_key=f"esc-contradict-{reply.item_id}-{reply.reply_day}",
                )
            )
            event_store.append(
                Event(
                    seq=0,
                    ts_sim=reply.reply_day * 24,
                    job_id=job_id,
                    type="item_status_changed",
                    payload_json=json.dumps(
                        {"item_id": reply.item_id, "new_status": "escalated"}, sort_keys=True
                    ),
                    idem_key=None,
                )
            )
            results["escalations_created"] += 1

        if mcp_resp.needs_human:
            telemetry["needs_human_reasons"].append(
                mcp_resp.needs_human_reason or f"Reply review required for {reply.item_id}"
            )
            if not verification.verified or scan_meta.get("injection_seen"):
                telemetry["verification_failed"] = True

        # Only mutate commitment when quote is verified AND input is not security-tainted
        if (
            verification.verified
            and not scan_meta.get("injection_seen")
            and classified.classification.value == "confirmed_date"
            and classified.extracted_date is not None
        ):
            event_store.append(
                Event(
                    seq=0,
                    ts_sim=reply.reply_day * 24,
                    job_id=job_id,
                    type="commitment_changed",
                    payload_json=json.dumps(
                        {"item_id": reply.item_id, "committed_day": classified.extracted_date},
                        sort_keys=True,
                    ),
                    idem_key=None,
                )
            )
            event_store.append(
                Event(
                    seq=0,
                    ts_sim=reply.reply_day * 24,
                    job_id=job_id,
                    type="item_status_changed",
                    payload_json=json.dumps(
                        {"item_id": reply.item_id, "new_status": "confirmed"}, sort_keys=True
                    ),
                    idem_key=None,
                )
            )
        elif classified.classification.value == "refusal":
            event_store.append(
                Event(
                    seq=0,
                    ts_sim=reply.reply_day * 24,
                    job_id=job_id,
                    type="escalation_created",
                    payload_json=json.dumps(
                        {"item_id": reply.item_id, "reason": "Vendor refused delivery"},
                        sort_keys=True,
                    ),
                    idem_key=f"esc-refusal-{reply.item_id}-{reply.reply_day}",
                )
            )
            event_store.append(
                Event(
                    seq=0,
                    ts_sim=reply.reply_day * 24,
                    job_id=job_id,
                    type="item_status_changed",
                    payload_json=json.dumps(
                        {"item_id": reply.item_id, "new_status": "escalated"}, sort_keys=True
                    ),
                    idem_key=None,
                )
            )
            results["escalations_created"] += 1

        results["replies_processed"] += 1

    if new_replies:
        event_store.append(
            Event(
                seq=0,
                ts_sim=current_day * 24,
                job_id=job_id,
                type="security_taint_updated",
                payload_json=json.dumps(ctx["security_state"].to_dict(), sort_keys=True),
                idem_key=None,
            )
        )


def _run_day_tick(
    ctx: dict,
    job_id: str,
    step_day: int,
    job_type: str,
    results: dict[str, int],
    telemetry: dict[str, Any],
) -> None:
    """Process one simulated day deterministically: replies -> escalations -> eligible chases."""
    settings = get_settings()
    event_store: EventStore = ctx["event_store"]
    job_projection: JobProjection = ctx["job_projection"]
    approval_gate: ApprovalGate = ctx["approval_gate"]

    job_projection.rebuild_incremental()

    # 1. Deliver vendor replies due on or before step_day before drafting new chases
    _process_vendor_replies(ctx, job_id, step_day, event_store, results, telemetry)
    job_projection.rebuild_incremental()

    if job_type == "schedule_risk_audit":
        return

    # 2. Check 2-strike escalations across all active items (independent of chase eligibility)
    tick_events = event_store.get_all_events(job_id)
    escalations = get_items_requiring_escalation(
        event_store, job_id, max_unanswered_chases=settings.max_unanswered_chases, events=tick_events
    )
    for item_state, esc_reason in escalations:
        event_store.append(
            Event(
                seq=0,
                ts_sim=step_day * 24,
                job_id=job_id,
                type="escalation_created",
                payload_json=json.dumps(
                    {
                        "item_id": item_state.item_id,
                        "reason": esc_reason,
                        "chase_count": item_state.chase_count,
                        "unanswered_chases": item_state.effective_unanswered_chases,
                    },
                    sort_keys=True,
                ),
                idem_key=f"esc-{item_state.item_id}",
            )
        )
        event_store.append(
            Event(
                seq=0,
                ts_sim=step_day * 24,
                job_id=job_id,
                type="item_status_changed",
                payload_json=json.dumps(
                    {"item_id": item_state.item_id, "new_status": "escalated"}, sort_keys=True
                ),
                idem_key=None,
            )
        )
        _record_specialist_audit(
            ctx,
            job_id=job_id,
            sim_day=step_day,
            specialist="policy",
            kind="escalation",
            decision="STEP_UP",
            reason=esc_reason,
            extra={"item_id": item_state.item_id},
        )
        results["escalations_created"] += 1
        telemetry["needs_human_reasons"].append(f"{item_state.item_id}: {esc_reason}")

    if escalations:
        tick_events = event_store.get_all_events(job_id)

    # 3. Evaluate eligible chases (reusing single snapshot of tick_events)
    eligible = get_items_eligible_for_chase(
        event_store,
        job_id,
        step_day,
        lateness_threshold_days=settings.lateness_threshold_days,
        submittal_lateness_threshold_days=settings.submittal_lateness_threshold_days,
        chase_cooldown_days=settings.chase_cooldown_days,
        max_unanswered_chases=settings.max_unanswered_chases,
        events=tick_events,
    )
    requested, decided, _sent = _approval_maps(event_store, job_id, events=tick_events)
    state = job_projection.rebuild_incremental()

    for item_state, decision in eligible:
        chase_number = item_state.chase_count + 1
        existing = _matching_email_approval(requested, item_state.item_id, chase_number)
        if existing is not None:
            approval_id = existing["approval_id"]
            decision_status = decided.get(approval_id)
            if decision_status in (None, "rejected"):
                continue
            ok, _err = _dispatch_action(ctx, job_id, existing, step_day * 24)
            if ok:
                results["chases_sent"] += 1
                results["emails_sent"] += 1
            continue

        item_data = state.items.get(item_state.item_id, {})
        vendor_email = str(item_data.get("vendor_email") or "").strip()
        if "@" not in vendor_email or any(ch.isspace() for ch in vendor_email):
            telemetry["needs_human_reasons"].append(
                f"Missing or invalid vendor email for {item_state.item_id}"
            )
            event_store.append(
                Event(
                    seq=0,
                    ts_sim=step_day * 24,
                    job_id=job_id,
                    type="escalation_created",
                    payload_json=json.dumps(
                        {"item_id": item_state.item_id, "reason": "Missing valid vendor email"},
                        sort_keys=True,
                    ),
                    idem_key=f"esc-email-{item_state.item_id}",
                )
            )
            results["escalations_created"] += 1
            continue

        # Draft BEFORE requesting approval so human signs off on exact email text
        draft, draft_resp = draft_chase_email(
            {
                "item_id": item_state.item_id,
                "vendor": item_state.vendor,
                "vendor_email": vendor_email,
                "days_late": decision.days_late,
                "item_type": item_state.item_type,
            },
            ctx["llm_client"],
        )
        telemetry["models"].add(draft_resp.model)
        telemetry["cost_usd"] += draft_resp.cost_usd
        telemetry["llm_latency_ms"] += draft_resp.latency_ms

        approval_body = {
            "item_id": item_state.item_id,
            "days_late": decision.days_late,
            "vendor": item_state.vendor,
            "vendor_id": item_state.vendor_id or item_state.vendor,
            "vendor_email": vendor_email,
            "item_type": item_state.item_type,
            "chase_number": chase_number,
            "subject": draft.subject,
            "body": draft.body,
        }

        approval = approval_gate.request_approval(
            job_id=job_id,
            action_type="send_email",
            target=vendor_email,
            payload=approval_body,
            ts_sim=step_day * 24,
        )
        approval_event = {
            "approval_id": approval.approval_id,
            "action_type": "send_email",
            "target": vendor_email,
            "payload": approval_body,
        }
        requested[approval.approval_id] = approval_event

        can_exec, _reason = approval_gate.can_execute(approval.approval_id, job_id)
        if not can_exec:
            continue

        ok, _err = _dispatch_action(ctx, job_id, approval_event, step_day * 24)
        if ok:
            results["chases_sent"] += 1
            results["emails_sent"] += 1


@mcp.tool
def advance_clock(job_id: str, days: int) -> dict:
    """
    Advance simulated time day-by-day, process due vendor replies, evaluate chase policy
    and 2-strike escalations, draft pending approvals, and refresh CPM schedule risk.
    """
    started = time.perf_counter()
    if not _job_exists(job_id):
        return _finish(
            {"job_id": job_id, "status": "not_found", "message": "Job not found."},
            confidence=0.0,
            needs_human=True,
            needs_human_reason="Job record does not exist.",
            started=started,
        )

    ctx = get_job_context(job_id)
    event_store: EventStore = ctx["event_store"]
    clock: SimulatedClock = ctx["clock"]
    job_projection: JobProjection = ctx["job_projection"]
    outbox_projection: OutboxProjection = ctx["outbox_projection"]
    world_data = ctx["world_data"]
    settings = get_settings()

    start_day = clock.current_day
    if days > 0:
        clock.advance_daily_ticks(days)
    current_day = clock.current_day

    job_projection.rebuild_incremental()
    job_type = job_projection.state.job_type or "expedite_procurement"

    results = {
        "current_day": current_day,
        "chases_sent": 0,
        "escalations_created": 0,
        "replies_processed": 0,
        "emails_sent": 0,
    }
    telemetry: dict[str, Any] = {
        "models": set(),
        "cost_usd": 0.0,
        "llm_latency_ms": 0,
        "needs_human_reasons": [],
        "verification_failed": False,
    }

    if days > 0:
        for step_day in range(start_day + 1, current_day + 1):
            _run_day_tick(ctx, job_id, step_day, job_type, results, telemetry)
    else:
        _run_day_tick(ctx, job_id, current_day, job_type, results, telemetry)

    job_projection.rebuild_incremental()
    job_projection.save_checksum()
    outbox_projection.rebuild_incremental()
    outbox_projection.save_checksum()

    updated_state = job_projection.state
    requested, decided, _sent = _approval_maps(event_store, job_id)
    pending = [
        _pending_view(payload)
        for approval_id, payload in requested.items()
        if decided.get(approval_id) is None
        and not (payload.get("auto_approved") is True)
        and payload.get("action_type") in ("send_email", "place_order")
    ]

    # Sort pending approvals by schedule criticality (critical float=0 first, then days_late desc)
    cached_sched = ctx.get("_schedule_cache")
    if cached_sched is not None:
        schedule, cpm, downstream_counts = cached_sched
    else:
        schedule = load_schedule(world_data)
        cpm = schedule.calculate_cpm()
        downstream_counts = compute_downstream_counts(schedule)
        ctx["_schedule_cache"] = (schedule, cpm, downstream_counts)

    # Persist calibrated risk_score onto items in JobProjection
    all_ranked = rank_items_by_risk(
        list(updated_state.items.values()),
        cpm,
        current_day,
        downstream_counts=downstream_counts,
    )
    risk_score_map = {r.item_id: r.risk_score for r in all_ranked}
    if risk_score_map:
        event_store.append(
            Event(
                seq=0,
                ts_sim=current_day * 24,
                job_id=job_id,
                type="risk_scores_updated",
                payload_json=json.dumps({"scores": risk_score_map}, sort_keys=True),
                idem_key=None,
            )
        )
        updated_state = job_projection.rebuild_incremental()
        job_projection.save_checksum()

    # Attach security taint warnings on pending approvals when job has seen untrusted instructions
    for p in pending:
        taint_hits = ctx["security_state"].check_egress_taint(f"{p.get('subject', '')}\n{p.get('body', '')}")
        if taint_hits:
            p["taint_warnings"] = taint_hits

    pending.sort(
        key=lambda p: (
            cpm.get(
                (updated_state.items.get(p["item_id"], {}) or {}).get("activity_id", ""),
                None,
            ).total_float
            if (updated_state.items.get(p["item_id"], {}) or {}).get("activity_id", "") in cpm
            else 9999,
            -(p.get("days_late") or 0),
            p.get("item_id") or "",
        )
    )

    quotes = reply_quotes_from_events(event_store.get_all_events(job_id))
    risk_top_10, findings = build_risk_report(
        world_data,
        updated_state.items,
        current_day,
        quotes,
        root=_project_root(),
        inferred_confidence=settings.inferred_confidence,
    )
    pm_digest = build_pm_digest(
        job_id=job_id,
        job_type=job_type,
        current_day=current_day,
        world_data=world_data,
        items=updated_state.items,
        pending_approvals=pending,
        escalations=updated_state.escalations,
        risk_top_10=risk_top_10,
    )

    needs_human = len(pending) > 0 or bool(telemetry["needs_human_reasons"])
    reasons: list[str] = []
    if pending:
        reasons.append(f"{len(pending)} chase emails are ready and have not been sent.")
    reasons.extend(telemetry["needs_human_reasons"])
    reason = "; ".join(dict.fromkeys(reasons)) if reasons else None

    confidence = min((finding.confidence for finding in findings), default=1.0)
    if any(not row.get("source_verified") for row in risk_top_10) or telemetry["verification_failed"]:
        needs_human = True
        confidence = 0.0
        reason = reason or "A risk line or reply could not be verified from project sources."

    # Keep POLICY_MODEL primary unless a real external model was invoked
    real_models = [m for m in telemetry["models"] if m and m != "fake-llm-v1"]
    reported_model = ", ".join(sorted(real_models)) if real_models else POLICY_MODEL

    _record_specialist_audit(
        ctx,
        job_id=job_id,
        sim_day=current_day,
        specialist="risk_and_policy",
        kind="advance_clock",
        decision="STEP_UP" if needs_human else "ALLOW",
        reason=reason or f"Advanced to day {current_day}",
        model=reported_model,
        cost_usd=round(telemetry["cost_usd"], 6),
        latency_ms=int((time.perf_counter() - started) * 1000),
    )

    return _finish(
        {
            "job_id": job_id,
            "job_type": job_type,
            "current_day": current_day,
            "actions": results,
            "items": updated_state.items,
            "pending_approvals": pending,
            "escalations": updated_state.escalations,
            "risk_top_10": risk_top_10,
            "pm_digest": pm_digest,
        },
        findings=findings,
        needs_human=needs_human,
        needs_human_reason=reason,
        confidence=confidence,
        model=reported_model,
        cost_usd=round(telemetry["cost_usd"], 6),
        started=started,
    )


@mcp.tool
def get_state(job_id: str) -> dict:
    """Return the current reconstructed job state."""
    started = time.perf_counter()
    if not _job_exists(job_id):
        return _finish(
            {"job_id": job_id, "status": "not_found", "message": "Job not found."},
            confidence=0.0,
            needs_human=True,
            needs_human_reason="Job record does not exist.",
            started=started,
        )

    ctx = get_job_context(job_id)
    job_projection: JobProjection = ctx["job_projection"]
    clock: SimulatedClock = ctx["clock"]
    event_store: EventStore = ctx["event_store"]

    job_projection.verify_and_rebuild_if_needed()
    state = job_projection.state
    requested, decided, _sent = _approval_maps(event_store, job_id)
    pending = [
        _pending_view(payload)
        for approval_id, payload in requested.items()
        if decided.get(approval_id) is None
        and not (payload.get("auto_approved") is True)
        and payload.get("action_type") in ("send_email", "place_order")
    ]
    needs_human = len(pending) > 0 or len(state.escalations) > 0
    reason = (
        f"{len(pending)} chase emails are ready and have not been sent."
        if pending
        else (f"{len(state.escalations)} open escalations require review." if state.escalations else None)
    )

    return _finish(
        {
            "job_id": job_id,
            "job_type": state.job_type,
            "status": state.status,
            "current_day": state.current_day,
            "items": state.items,
            "pending_approvals": pending,
            "escalations": state.escalations,
            "ts_sim": clock.ts_sim,
        },
        needs_human=needs_human,
        needs_human_reason=reason,
        started=started,
    )


@mcp.tool
def get_log(job_id: str) -> dict:
    """Return the append-only event history for the job in sequence order, including chain integrity."""
    started = time.perf_counter()
    if not _job_exists(job_id):
        return _finish(
            {"job_id": job_id, "status": "not_found", "message": "Job not found."},
            confidence=0.0,
            needs_human=True,
            needs_human_reason="Job record does not exist.",
            started=started,
        )

    ctx = get_job_context(job_id)
    event_store: EventStore = ctx["event_store"]
    events = event_store.get_all_events(job_id)
    chain_ok, chain_msg = event_store.verify_chain(job_id)

    return _finish(
        {
            "job_id": job_id,
            "chain_verified": chain_ok,
            "chain_status": chain_msg,
            "events": [
                {
                    "seq": e.seq,
                    "ts_sim": e.ts_sim,
                    "type": e.type,
                    "payload": json.loads(e.payload_json),
                    "idem_key": e.idem_key,
                    "hash": e.hash,
                }
                for e in events
            ],
        },
        started=started,
    )


def _find_approval_job_id(approval_id: str) -> str | None:
    """Locate the job owning approval_id across memory and persisted job-*.db files."""
    for job_id, ctx in _job_stores.items():
        requested, _, _ = _approval_maps(ctx["event_store"], job_id)
        if approval_id in requested:
            return job_id

    hmac_key = _audit_key()
    for path in sorted(_db_dir().glob("job-*.db"), reverse=True):
        match = _JOB_DB_RE.match(path.name)
        if not match:
            continue
        candidate_job_id = path.stem
        store = EventStore(path, hmac_key=hmac_key)
        requested, _, _ = _approval_maps(store, candidate_job_id)
        if approval_id in requested:
            return candidate_job_id
    return None


@mcp.tool
def approve_action(approval_id: str, decision: str, reason: str | None = None) -> dict:
    """
    Accept an explicit human decision ('approved' or 'rejected') with optional reason.
    Works across restarts by scanning persisted job logs if needed.
    Executes at most once via Outbox and stamps events with current simulated time.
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

    owning_job_id = _find_approval_job_id(approval_id)
    if owning_job_id is None:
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

    ctx = get_job_context(owning_job_id)
    event_store: EventStore = ctx["event_store"]
    approval_gate: ApprovalGate = ctx["approval_gate"]
    clock: SimulatedClock = ctx["clock"]
    requested, decided, sent = _approval_maps(event_store, owning_job_id)
    payload = requested[approval_id]

    already = decided.get(approval_id)
    current_ts = clock.ts_sim
    if already is None:
        approval_gate.decide(
            approval_id=approval_id,
            job_id=owning_job_id,
            decision=normalized,
            decided_by="human",
            ts_sim=current_ts,
            reason=reason,
        )
        already = normalized

    _record_specialist_audit(
        ctx,
        job_id=owning_job_id,
        sim_day=current_ts // 24,
        specialist="human_approver",
        kind="approve_action",
        decision=already,
        reason=reason or f"Human marked {approval_id} as {already}",
        extra={"approval_id": approval_id},
    )

    sent_now = False
    dispatch_err: Optional[str] = None
    if already == "approved":
        sent_now, dispatch_err = _dispatch_action(ctx, owning_job_id, payload, current_ts)

    ctx["job_projection"].rebuild()
    ctx["job_projection"].save_checksum()
    ctx["outbox_projection"].rebuild()
    ctx["outbox_projection"].save_checksum()

    if dispatch_err is not None:
        return _finish(
            {
                "approval_id": approval_id,
                "job_id": owning_job_id,
                "decision": already,
                "status": "failed",
                "email_sent": False,
                "message": f"Dispatch failed: {dispatch_err}",
            },
            confidence=0.0,
            needs_human=True,
            needs_human_reason=dispatch_err,
            started=started,
        )

    if already == "approved":
        action_label = (
            "Order placed."
            if payload.get("action_type") == "place_order"
            else "Chase email sent."
        )
        message = action_label if sent_now else "Already sent. No second email."
        status = "approved"
    else:
        message = "Rejected. The email will not be sent."
        status = "rejected"

    return _finish(
        {
            "approval_id": approval_id,
            "job_id": owning_job_id,
            "decision": already,
            "status": status,
            "email_sent": sent_now or approval_id in sent,
            "message": message,
        },
        started=started,
    )


@mcp.tool
def request_order(job_id: str, item_id: str, quantity: int = 1, notes: str = "") -> dict:
    """Request human approval for an irreversible place_order action on a procurement item."""
    started = time.perf_counter()
    if not _job_exists(job_id):
        return _finish(
            {"job_id": job_id, "status": "not_found", "message": "Job not found."},
            confidence=0.0,
            needs_human=True,
            needs_human_reason="Job record does not exist.",
            started=started,
        )

    ctx = get_job_context(job_id)
    state = ctx["job_projection"].rebuild()
    item = state.items.get(item_id)
    if item is None:
        return _finish(
            {"job_id": job_id, "item_id": item_id, "status": "not_found", "message": "Item not found."},
            confidence=0.0,
            needs_human=True,
            needs_human_reason="Item ID not found in job.",
            started=started,
        )

    target = str(item.get("vendor_email") or "")
    ts_sim = ctx["clock"].ts_sim
    approval = ctx["approval_gate"].request_approval(
        job_id=job_id,
        action_type="place_order",
        target=target,
        payload={
            "item_id": item_id,
            "vendor": item.get("vendor"),
            "vendor_email": target,
            "quantity": quantity,
            "notes": notes,
        },
        ts_sim=ts_sim,
    )
    can_exec, _ = ctx["approval_gate"].can_execute(approval.approval_id, job_id)
    if can_exec:
        _dispatch_action(
            ctx,
            job_id,
            {
                "approval_id": approval.approval_id,
                "action_type": "place_order",
                "target": target,
                "payload": {
                    "item_id": item_id,
                    "vendor": item.get("vendor"),
                    "quantity": quantity,
                    "notes": notes,
                },
            },
            ts_sim,
        )
        return _finish(
            {"job_id": job_id, "approval_id": approval.approval_id, "status": "approved", "order_placed": True},
            started=started,
        )

    return _finish(
        {
            "job_id": job_id,
            "approval_id": approval.approval_id,
            "item_id": item_id,
            "status": "pending_approval",
            "order_placed": False,
        },
        needs_human=True,
        needs_human_reason=f"Order placement for {item_id} requires human sign-off.",
        started=started,
    )


@mcp.tool
def complete_item(job_id: str, item_id: str, notes: str = "") -> dict:
    """Mark an item delivered/completed and close the job if all items are completed or cancelled."""
    started = time.perf_counter()
    if not _job_exists(job_id):
        return _finish(
            {"job_id": job_id, "status": "not_found", "message": "Job not found."},
            confidence=0.0,
            needs_human=True,
            needs_human_reason="Job record does not exist.",
            started=started,
        )

    ctx = get_job_context(job_id)
    event_store: EventStore = ctx["event_store"]
    ts_sim = ctx["clock"].ts_sim
    state = ctx["job_projection"].rebuild()
    if item_id not in state.items:
        return _finish(
            {"job_id": job_id, "item_id": item_id, "status": "not_found", "message": "Item not found."},
            confidence=0.0,
            needs_human=True,
            needs_human_reason="Item not found.",
            started=started,
        )

    event_store.append(
        Event(
            seq=0,
            ts_sim=ts_sim,
            job_id=job_id,
            type="item_status_changed",
            payload_json=json.dumps(
                {"item_id": item_id, "new_status": "completed", "notes": notes}, sort_keys=True
            ),
            idem_key=None,
        )
    )
    updated = ctx["job_projection"].rebuild()
    if all(it.get("status") in ("completed", "cancelled") for it in updated.items.values()):
        event_store.append(
            Event(
                seq=0,
                ts_sim=ts_sim,
                job_id=job_id,
                type="job_completed",
                payload_json=json.dumps({}, sort_keys=True),
                idem_key=f"job-completed-{job_id}",
            )
        )
        updated = ctx["job_projection"].rebuild()
    ctx["job_projection"].save_checksum()

    return _finish(
        {
            "job_id": job_id,
            "item_id": item_id,
            "item_status": "completed",
            "job_status": updated.status,
        },
        started=started,
    )


@mcp.tool
def get_pm_report(job_id: str) -> dict:
    """Return a PM-readable schedule-risk digest, audit verification, and chronological log view."""
    started = time.perf_counter()
    if not _job_exists(job_id):
        return _finish(
            {"job_id": job_id, "status": "not_found", "message": "Job not found."},
            confidence=0.0,
            needs_human=True,
            needs_human_reason="Job record does not exist.",
            started=started,
        )

    ctx = get_job_context(job_id)
    event_store: EventStore = ctx["event_store"]
    state = ctx["job_projection"].rebuild()
    current_day = state.current_day
    requested, decided, _ = _approval_maps(event_store, job_id)
    pending = [
        _pending_view(p)
        for aid, p in requested.items()
        if decided.get(aid) is None and not p.get("auto_approved")
    ]
    quotes = reply_quotes_from_events(event_store.get_all_events(job_id))
    risk_top_10, findings = build_risk_report(
        ctx["world_data"], state.items, current_day, quotes, root=_project_root()
    )
    digest = build_pm_digest(
        job_id=job_id,
        job_type=state.job_type,
        current_day=current_day,
        world_data=ctx["world_data"],
        items=state.items,
        pending_approvals=pending,
        escalations=state.escalations,
        risk_top_10=risk_top_10,
    )
    chain_ok, chain_msg = event_store.verify_chain(job_id)
    return _finish(
        {
            "job_id": job_id,
            "digest": digest,
            "risk_top_10": risk_top_10,
            "pending_approvals": pending,
            "escalations": state.escalations,
            "chain_verified": chain_ok,
            "chain_status": chain_msg,
            "audit_view": render_audit_view(_db_dir() / "audit.jsonl"),
        },
        findings=findings,
        confidence=min((f.confidence for f in findings), default=1.0),
        needs_human=bool(pending or state.escalations),
        started=started,
    )


def main():
    """Run the MCP server with live production safety lock enabled."""
    import os

    os.environ["IS_SERVER_RUNTIME"] = "true"
    get_settings.cache_clear()
    transport = os.environ.get("MCP_TRANSPORT", "http")
    port = int(os.environ.get("MCP_PORT", "8000"))
    mcp.run(transport=transport, port=port)


if __name__ == "__main__":
    main()
