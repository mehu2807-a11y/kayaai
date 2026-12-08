"""Run one expediting job from day 0 through day 15."""

from __future__ import annotations

import json
import os
import shutil
from collections import Counter
from pathlib import Path

DEMO_DIR = Path("./data/demo")
if DEMO_DIR.exists():
    shutil.rmtree(DEMO_DIR)
DEMO_DIR.mkdir(parents=True)

os.environ["DATABASE_PATH"] = str(DEMO_DIR / "demo.db")
os.environ["AUTO_APPROVE_IN_TESTS"] = "false"
os.environ["USE_FAKE_LLM"] = "true"
os.environ["IS_SERVER_RUNTIME"] = "false"

from engine.config import get_settings

get_settings.cache_clear()

import engine.server as server_module

server_module._job_stores.clear()
server_module._job_counter = 0

from engine.server import advance_clock, approve_action, get_log, get_pm_report, get_state, start_job

JOB = (
    "Chase every submittal and purchase order more than a week late, "
    "update the log as vendors reply, and tell me which ones put the schedule at risk."
)


def header(text: str) -> None:
    print("\n" + "=" * 72)
    print(text)
    print("=" * 72)


def chase_count(job_id: str) -> int:
    log = get_log(job_id)
    return sum(1 for event in log["result"]["events"] if event["type"] == "chase_sent")


def main() -> None:
    header("1. The job, in plain English")
    print(JOB)
    created = start_job(JOB)
    job_id = created["result"]["job_id"]
    print(f"Job {job_id} ({created['result']['job_type']}) opened with {created['result']['items_count']} items.")
    print(f"Model: {created['model']}  cost: ${created['cost_usd']:.2f}  {created['latency_ms']} ms")

    header("2. Day 14 — emails are waiting with drafted preview, none sent")
    moved = advance_clock(job_id, days=14)
    pending = moved["result"]["pending_approvals"]
    print(f"Simulated day: {moved['result']['current_day']}")
    print(f"Emails sent: {moved['result']['actions']['emails_sent']}")
    print(f"Needs a person: {moved['needs_human']} — {moved['needs_human_reason']}")
    print(f"Drafted chases waiting: {len(pending)}")
    for item in pending[:3]:
        print(
            f"  {item['approval_id']}  {item['item_id']}  {item['vendor']}  "
            f"{item['days_late']}d late  ->  {item['vendor_email']}  [{item['subject']}]"
        )
    if len(pending) > 3:
        print(f"  ... {len(pending) - 3} more")

    world = json.loads(Path("sample_data/world.json").read_text(encoding="utf-8"))
    behavior = {vendor["name"]: vendor["behavior"] for vendor in world["vendors"]}
    will_reply = [
        item
        for item in pending
        if behavior.get(item["vendor"]) in ("double_reply", "changes_date")
    ]
    approve = will_reply[0]
    silent = [item for item in pending if behavior.get(item["vendor"]) == "never_replies"]
    reject = silent[0]
    print(f"Approving {approve['vendor']} ({behavior[approve['vendor']]}).")
    print(f"Rejecting {reject['vendor']} ({behavior[reject['vendor']]}).")

    header("3. A person approves one email and rejects the next")
    approved = approve_action(approve["approval_id"], "approved")
    rejected = approve_action(reject["approval_id"], "rejected", reason="Hold pending review")
    print(f"Approved {approve['item_id']}: {approved['result']['message']}")
    print(f"Rejected {reject['item_id']}: {rejected['result']['message']}")
    print(f"Chase emails in the log: {chase_count(job_id)}")
    mail_srv = server_module.get_job_context(job_id)["mail_server"]
    print(f"Actual messages persisted in MockMailServer: {mail_srv.get_message_count(job_id)}")

    header("4. Approving the same email again does not send a second copy")
    again = approve_action(approve["approval_id"], "approved")
    print(again["result"]["message"])
    print(f"Chase emails in the log: {chase_count(job_id)}")

    header("5. Restart — memory is wiped, approve/get_state resume from SQLite")
    server_module._job_stores.clear()
    restored = get_state(job_id)
    print(f"Restored {restored['result']['job_id']} at day {restored['result']['current_day']}")
    print(f"Items: {len(restored['result']['items'])}")
    print(f"Still waiting: {len(restored['result']['pending_approvals'])}")
    print(f"Chase emails in the log after restart: {chase_count(job_id)}")

    header("6. Another day passes — approved vendor confirmed without duplicate send")
    later = advance_clock(job_id, days=1)
    harbor = get_state(job_id)["result"]["items"][approve["item_id"]]
    print(f"Day {later['result']['current_day']}")
    print(f"New emails this step: {later['result']['actions']['emails_sent']}")
    print(f"Chase emails in the log: {chase_count(job_id)}")
    print(
        f"{approve['item_id']} reply status: {harbor['status']}, "
        f"committed day: {harbor['current_committed_day']}"
    )
    print(f"Drafts still waiting (not sent): {len(later['result']['pending_approvals'])}")

    header("7. Schedule risk & PM digest, each line quoted from the project files")
    print(f"Confidence: {later['confidence']}   findings: {len(later['findings'])}")
    print(f"PM Digest: {later['result']['pm_digest']['summary_text']}")
    for row in later["result"]["risk_top_10"][:5]:
        print(
            f"  {row['rank']:2d}. {row['item_id']}  {row['vendor'][:22]:22s}  "
            f"{row['risk_classification']:6s}  slip {row['expected_slip']}d  "
            f"float {row['available_float']}d  cited={row['source_verified']}"
        )
    first = later["findings"][0]
    print("\nExample finding:")
    print(f"  {first['claim']}")
    for evidence in first["evidence"]:
        preview = evidence["quote"].replace("\n", " ")
        if len(preview) > 140:
            preview = preview[:137] + "..."
        print(f"  source: {evidence['doc']}")
        print(f"  quote:  {preview}")

    header("8. Tamper-evident event log & audit verification")
    log = get_log(job_id)
    pm = get_pm_report(job_id)
    print(f"Hash/HMAC chain intact: {log['result']['chain_verified']} ({log['result']['chain_status']})")
    counts = Counter(event["type"] for event in log["result"]["events"])
    for name, count in sorted(counts.items()):
        print(f"  {name}: {count}")
    print(f"Audit log verified: {pm['result']['chain_verified']}")

    header("Done")


if __name__ == "__main__":
    main()
