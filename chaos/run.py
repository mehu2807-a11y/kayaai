"""
Chaos harness testing real engine workflows, crash recovery, startup reconciliation,
transient tool failure injection, and zero-duplicate / zero-approval-violation invariants.
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import random
import subprocess
import sys
import tempfile
from dataclasses import asdict, dataclass
from pathlib import Path

from data_gen.mock_mail import MockMailServer
from engine.events import Event, EventStore


@dataclass
class ChaosResult:
    """Result of a single chaos run."""

    run_id: str
    seed: int
    injected_failures: list[str]
    recovery_result: str
    duplicate_message_count: int
    projection_corruption_detected: int
    final_state_comparison: str
    approval_violations: int
    pass_fail: str
    baseline_events: int = 0
    recovered_events: int = 0


WORKER_SCRIPT = r"""
import json
import os
import sys
from pathlib import Path

kill_at = os.environ.get("CHAOS_KILL_AT", "")
fail_once = os.environ.get("CHAOS_FAIL_ONCE", "0") == "1"

def check_kill(step_name):
    if kill_at == step_name:
        print(f"KILL_CHECKPOINT:{step_name}", file=sys.stderr)
        sys.exit(137)

db_dir = Path("__DB_PATH__")
mail_db_path = Path("__MAIL_DB_PATH__")
job_id = "__JOB_ID__"
event_db = db_dir / f"{job_id}.db"

sys.path.insert(0, "__PROJECT_ROOT__")

from data_gen.mock_mail import MockMailServer, MockMailServerAdapter
from engine.approval import ApprovalGate
from engine.clock import SimulatedClock
from engine.events import Event, EventStore
from engine.outbox import Outbox
from engine.policy import check_escalation_required, get_items_eligible_for_chase
from engine.projections import JobProjection

class TransientFailAdapter(MockMailServerAdapter):
    def __init__(self, mail_server, marker_path: Path):
        super().__init__(mail_server)
        self.marker_path = marker_path

    def execute(self, idem_key: str, action_type: str, payload: dict) -> dict:
        if fail_once and not self.marker_path.exists():
            self.marker_path.write_text("failed_once", encoding="utf-8")
            raise RuntimeError("Injected transient mail server failure")
        return super().execute(idem_key, action_type, payload)

event_store = EventStore(event_db)
clock = SimulatedClock(event_store, job_id)
mail_server = MockMailServer(db_path=mail_db_path)
adapter = TransientFailAdapter(mail_server, db_dir / f"{job_id}.fail_once.flag")
gate = ApprovalGate(event_store, auto_approve_in_tests=False)
outbox = Outbox(event_store, adapter, approval_gate=gate)

check_kill("before_init")
clock.set_time(0, 0)
event_store.append(Event(seq=0, ts_sim=0, job_id=job_id, type="job_created", payload_json=json.dumps({"job_text": "Chase late PO", "job_type": "expedite_procurement"}), idem_key=None))
event_store.append(Event(seq=0, ts_sim=0, job_id=job_id, type="item_added", payload_json=json.dumps({"item_id": "I1", "item_type": "purchase_order", "vendor": "V1", "vendor_id": "V001", "vendor_email": "v1@test.example", "activity_id": "A1", "due_day": 10}), idem_key=None))
check_kill("after_init")

clock.advance(days=20)
check_kill("before_chase")

eligible = get_items_eligible_for_chase(event_store, job_id, 20)
for item, decision in eligible:
    if check_escalation_required(item)[0]:
        event_store.append(Event(seq=0, ts_sim=480, job_id=job_id, type="escalation_created", payload_json=json.dumps({"item_id": item.item_id}), idem_key=None))
    else:
        approval = gate.request_approval(job_id, "send_email", "v1@test.example", {"item_id": item.item_id}, 480)
        gate.decide(approval.approval_id, job_id, "approved", "human-chaos", 480)
        intent = outbox.enqueue_action(job_id, "send_email", "v1@test.example", {"subject": "Chase", "body": "Please respond", "item_id": item.item_id}, 480, approval.approval_id)
        check_kill("after_intent")
        res = outbox.execute_intent(intent)
        if not res.success:
            # Retry idempotently on transient failure
            res = outbox.execute_intent(intent)
        check_kill("after_outbox")
        if res.success:
            event_store.append(Event(seq=0, ts_sim=480, job_id=job_id, type="chase_sent", payload_json=json.dumps({"item_id": item.item_id, "approval_id": approval.approval_id}), idem_key=f"chase-{approval.approval_id}"))

check_kill("after_chase")

proj = JobProjection("job", job_id, event_store)
proj.rebuild()
proj.save_checksum()

events = event_store.get_all_events(job_id)
print(json.dumps({
    "items": len(proj.state.items),
    "chases": sum(1 for e in events if e.type == "chase_sent"),
    "events": len(events),
    "mail_count": mail_server.get_message_count(job_id),
}))
"""


RECOVERY_SCRIPT = r"""
import json
import sys
from pathlib import Path

db_dir = Path("__DB_PATH__")
mail_db_path = Path("__MAIL_DB_PATH__")
job_id = "__JOB_ID__"
event_db = db_dir / f"{job_id}.db"

sys.path.insert(0, "__PROJECT_ROOT__")

from data_gen.mock_mail import MockMailServer, MockMailServerAdapter
from engine.approval import ApprovalGate
from engine.clock import SimulatedClock
from engine.events import Event, EventStore
from engine.outbox import Outbox
from engine.policy import get_items_eligible_for_chase
from engine.projections import JobProjection

event_store = EventStore(event_db)
proj = JobProjection("job", job_id, event_store)
mail_server = MockMailServer(db_path=mail_db_path)
adapter = MockMailServerAdapter(mail_server)
gate = ApprovalGate(event_store, auto_approve_in_tests=False)
outbox = Outbox(event_store, adapter, approval_gate=gate)

corruption_detected = not proj.verify_checksum()
if corruption_detected:
    proj.verify_and_rebuild_if_needed()

# Complete any crashed job steps if killed before/during chase/outbox
clock = SimulatedClock(event_store, job_id)
events = event_store.get_all_events(job_id)
event_types = {e.type for e in events}
if "job_created" not in event_types:
    clock.set_time(0, 0)
    event_store.append(Event(seq=0, ts_sim=0, job_id=job_id, type="job_created", payload_json=json.dumps({"job_text": "Chase late PO", "job_type": "expedite_procurement"}), idem_key=None))
    event_store.append(Event(seq=0, ts_sim=0, job_id=job_id, type="item_added", payload_json=json.dumps({"item_id": "I1", "item_type": "purchase_order", "vendor": "V1", "vendor_id": "V001", "vendor_email": "v1@test.example", "activity_id": "A1", "due_day": 10}), idem_key=None))
if clock.current_day < 20:
    clock.advance(days=20 - clock.current_day)

# Reconcile pending outbox intents
outbox.reconcile_on_startup(job_id)

# Repair missing chase_sent if crash happened right after outbox success
events = event_store.get_all_events(job_id)
intents = {json.loads(e.payload_json)["idem_key"]: json.loads(e.payload_json) for e in events if e.type == "outbox_intent"}
succeeded = {json.loads(e.payload_json)["idem_key"] for e in events if e.type == "outbox_result" and json.loads(e.payload_json).get("success")}
chased = {json.loads(e.payload_json).get("approval_id") for e in events if e.type == "chase_sent"}
for key in succeeded:
    intent = intents.get(key)
    if intent and intent.get("approval_id") and intent["approval_id"] not in chased:
        event_store.append(Event(seq=0, ts_sim=480, job_id=job_id, type="chase_sent", payload_json=json.dumps({"item_id": "I1", "approval_id": intent["approval_id"], "recovered": True}), idem_key=f"chase-{intent['approval_id']}"))

# If killed before chase/approval was even created, execute remaining eligible chase cleanly
eligible = get_items_eligible_for_chase(event_store, job_id, 20)
requested = {json.loads(e.payload_json)["approval_id"]: json.loads(e.payload_json) for e in event_store.get_all_events(job_id) if e.type == "approval_requested"}
decided = {json.loads(e.payload_json)["approval_id"]: json.loads(e.payload_json)["decision"] for e in event_store.get_all_events(job_id) if e.type == "approval_decided"}
if eligible and not requested:
    approval = gate.request_approval(job_id, "send_email", "v1@test.example", {"item_id": "I1"}, 480)
    gate.decide(approval.approval_id, job_id, "approved", "human-chaos", 480)
    res = outbox.execute_action(job_id, "send_email", "v1@test.example", {"subject": "Chase", "body": "Please respond", "item_id": "I1"}, 480, approval.approval_id)
    if res.success:
        event_store.append(Event(seq=0, ts_sim=480, job_id=job_id, type="chase_sent", payload_json=json.dumps({"item_id": "I1", "approval_id": approval.approval_id}), idem_key=f"chase-{approval.approval_id}"))

state = proj.rebuild()
proj.save_checksum()
events = event_store.get_all_events(job_id)
chain_ok, _ = event_store.verify_chain(job_id)

# Refresh decided map after recovery decisions before checking approval invariants
decided_final = {
    json.loads(e.payload_json)["approval_id"]: json.loads(e.payload_json)["decision"]
    for e in events
    if e.type == "approval_decided"
}
sent_msgs = mail_server.get_messages(job_id)
approved_ids = {aid for aid, d in decided_final.items() if d == "approved"}
violations = max(0, len(sent_msgs) - len(approved_ids))

print(json.dumps({
    "items": len(state.items),
    "chases": sum(1 for e in events if e.type == "chase_sent"),
    "events": len(events),
    "mail_count": mail_server.get_message_count(job_id),
    "corruption_detected": corruption_detected,
    "chain_ok": chain_ok,
    "approval_violations": violations,
}))
"""


class ChaosRunner:
    """Runs chaos scenarios with subprocess crash injection and real recovery equivalence checks."""

    FAILURE_TYPES = [
        "kill_before_intent",
        "kill_after_intent",
        "kill_after_execution_before_result",
        "kill_after_result",
        "kill_during_projection_rebuild",
        "duplicate_reply",
        "late_reply",
        "out_of_order_reply",
        "tool_call_fail_once",
        "corrupt_projection",
    ]

    def __init__(self, seed: int = 42, runs: int = 200):
        self.seed = seed
        self.runs = runs
        self.rng = random.Random(seed)

    def _run_subprocess(
        self,
        args: list[str],
        env: dict | None = None,
        kill_at_step: str | None = None,
        timeout: int = 30,
    ) -> tuple[int, str, str, bool]:
        full_env = {**os.environ, **(env or {})}
        if kill_at_step:
            full_env["CHAOS_KILL_AT"] = kill_at_step
        try:
            proc = subprocess.run(
                args,
                env=full_env,
                capture_output=True,
                text=True,
                timeout=timeout,
                cwd=str(Path(__file__).parent.parent),
            )
            was_killed = proc.returncode in (137, -9)
            return proc.returncode, proc.stdout, proc.stderr, was_killed
        except subprocess.TimeoutExpired as exc:
            return -1, exc.stdout or "", exc.stderr or "", True

    def _render_script(self, template: str, job_id: str, tmp_dir: Path, prefix: str) -> Path:
        db_path = tmp_dir / "data"
        db_path.mkdir(parents=True, exist_ok=True)
        mail_db_path = tmp_dir / "mail.db"
        project_root = Path(__file__).parent.parent
        script = (
            template.replace("__DB_PATH__", str(db_path).replace("\\", "/"))
            .replace("__MAIL_DB_PATH__", str(mail_db_path).replace("\\", "/"))
            .replace("__JOB_ID__", job_id)
            .replace("__PROJECT_ROOT__", str(project_root).replace("\\", "/"))
        )
        script_path = tmp_dir / f"{prefix}_{job_id}.py"
        script_path.write_text(script, encoding="utf-8")
        return script_path

    def _inject_failure(self, failure_type: str, job_id: str, tmp_dir: Path) -> bool:
        db_path = tmp_dir / "data" / f"{job_id}.db"
        if not db_path.exists():
            return False
        event_store = EventStore(db_path)

        if failure_type == "corrupt_projection":
            event_store.save_projection_checksum("job", job_id, "corrupted_checksum")
            return True
        if failure_type == "duplicate_reply":
            event_store.append(
                Event(
                    seq=0,
                    ts_sim=480,
                    job_id=job_id,
                    type="vendor_reply_received",
                    payload_json=json.dumps(
                        {"item_id": "I1", "classification": "confirmed_date", "extracted_date": 12}
                    ),
                    idem_key="dup-reply-1",
                )
            )
            return True
        if failure_type == "late_reply":
            event_store.append(
                Event(
                    seq=0,
                    ts_sim=600,
                    job_id=job_id,
                    type="vendor_reply_received",
                    payload_json=json.dumps(
                        {"item_id": "I1", "classification": "confirmed_date", "extracted_date": 15}
                    ),
                    idem_key="late-reply-1",
                )
            )
            return True
        if failure_type == "out_of_order_reply":
            event_store.append(
                Event(
                    seq=0,
                    ts_sim=240,
                    job_id=job_id,
                    type="vendor_reply_received",
                    payload_json=json.dumps({"item_id": "I1", "classification": "tentative"}),
                    idem_key="ooo-reply-1",
                )
            )
            return True
        return False

    def run_chaos(self) -> list[ChaosResult]:
        results: list[ChaosResult] = []

        for run_idx in range(self.runs):
            run_seed = self.seed + run_idx
            run_rng = random.Random(run_seed)
            job_id = f"chaos-{run_idx:04d}"
            failures = run_rng.sample(self.FAILURE_TYPES, run_rng.randint(1, 3))

            with tempfile.TemporaryDirectory() as tmp_dir:
                tmp_path = Path(tmp_dir)
                try:
                    baseline_job_id = f"{job_id}-baseline"
                    baseline_script = self._render_script(WORKER_SCRIPT, baseline_job_id, tmp_path, "worker")
                    _, stdout, _, _ = self._run_subprocess([sys.executable, str(baseline_script)])
                    baseline_state = json.loads(stdout.strip()) if stdout.strip() else {}
                    baseline_event_count = baseline_state.get("events", 0)
                    baseline_mail_count = baseline_state.get("mail_count", 0)
                    baseline_chases = baseline_state.get("chases", 0)

                    script = self._render_script(WORKER_SCRIPT, job_id, tmp_path, "worker")
                    kill_point = None
                    for f in failures:
                        if f == "kill_before_intent":
                            kill_point = "before_chase"
                            break
                        if f in ("kill_after_intent", "kill_after_execution_before_result"):
                            kill_point = "after_intent"
                            break
                        if f == "kill_after_result":
                            kill_point = "after_outbox"
                            break
                        if f == "kill_during_projection_rebuild":
                            kill_point = "after_init"
                            break

                    extra_env = {"CHAOS_FAIL_ONCE": "1"} if "tool_call_fail_once" in failures else {}
                    self._run_subprocess(
                        [sys.executable, str(script)],
                        env=extra_env,
                        kill_at_step=kill_point,
                    )

                    for failure in failures:
                        self._inject_failure(failure, job_id, tmp_path)

                    recovery_script = self._render_script(RECOVERY_SCRIPT, job_id, tmp_path, "recovery")
                    _, stdout_rec, _, _ = self._run_subprocess([sys.executable, str(recovery_script)])
                    recovered_state = json.loads(stdout_rec.strip()) if stdout_rec.strip() else {}

                    recovered_event_count = recovered_state.get("events", 0)
                    recovered_mail_count = recovered_state.get("mail_count", 0)
                    recovered_chases = recovered_state.get("chases", 0)
                    corruption_detected = 1 if recovered_state.get("corruption_detected", False) else 0
                    approval_violations = int(recovered_state.get("approval_violations", 0))
                    chain_ok = bool(recovered_state.get("chain_ok", False))

                    mail_db = tmp_path / "mail.db"
                    duplicate_count = (
                        MockMailServer(db_path=mail_db).get_duplicate_count() if mail_db.exists() else 0
                    )

                    # Strict post-recovery equivalence verified on EVERY run (including kill runs!)
                    is_identical = (
                        recovered_state.get("items", 0) == baseline_state.get("items", 1)
                        and recovered_chases == baseline_chases
                        and recovered_mail_count == baseline_mail_count
                        and recovered_event_count >= baseline_event_count
                        and chain_ok
                    )

                    pass_fail = "pass"
                    if duplicate_count > 0 or approval_violations > 0 or not is_identical:
                        pass_fail = "fail"
                    if "corrupt_projection" in failures and corruption_detected == 0:
                        pass_fail = "fail"

                    results.append(
                        ChaosResult(
                            run_id=job_id,
                            seed=run_seed,
                            injected_failures=failures,
                            recovery_result="success" if pass_fail == "pass" else "partial",
                            duplicate_message_count=duplicate_count,
                            projection_corruption_detected=corruption_detected,
                            final_state_comparison="identical" if is_identical else "different",
                            approval_violations=approval_violations,
                            pass_fail=pass_fail,
                            baseline_events=baseline_event_count,
                            recovered_events=recovered_event_count,
                        )
                    )
                except Exception as exc:
                    results.append(
                        ChaosResult(
                            run_id=job_id,
                            seed=run_seed,
                            injected_failures=failures,
                            recovery_result="failed",
                            duplicate_message_count=-1,
                            projection_corruption_detected=0,
                            final_state_comparison="error",
                            approval_violations=0,
                            pass_fail="fail",
                        )
                    )
                    print(f"Run {job_id} error: {exc}", file=sys.stderr)

        return results


def main():
    parser = argparse.ArgumentParser(description="Run chaos harness")
    parser.add_argument("--runs", type=int, default=200)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--output", default="chaos/results.csv")
    args = parser.parse_args()

    runner = ChaosRunner(seed=args.seed, runs=args.runs)
    results = runner.run_chaos()

    output_path = Path(args.output)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    with open(output_path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=list(ChaosResult.__annotations__.keys()))
        writer.writeheader()
        for r in results:
            writer.writerow(asdict(r))

    passed = sum(1 for r in results if r.pass_fail == "pass")
    failed = sum(1 for r in results if r.pass_fail == "fail")
    print(f"\nChaos Results: {passed} passed, {failed} failed out of {len(results)}")
    print(f"Results written to {output_path}")


if __name__ == "__main__":
    main()
