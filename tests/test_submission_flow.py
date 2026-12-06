"""The path a judge will see: wait, approve once, restart, cite sources."""

import os

from engine.config import get_settings


def _reset(tmp_path):
    os.environ["DATABASE_PATH"] = str(tmp_path / "test.db")
    os.environ["AUTO_APPROVE_IN_TESTS"] = "false"
    os.environ["USE_FAKE_LLM"] = "true"
    get_settings.cache_clear()
    import engine.server as server_module

    server_module._job_stores.clear()
    server_module._job_counter = 0
    return server_module


def test_approval_sends_once_and_cites_risk(tmp_path):
    server_module = _reset(tmp_path)
    from engine.server import advance_clock, approve_action, get_log, get_state, start_job

    created = start_job("Chase late submittals and rank schedule risk")
    job_id = created["result"]["job_id"]

    waiting = advance_clock(job_id, days=14)
    assert waiting["result"]["actions"]["emails_sent"] == 0
    assert waiting["needs_human"] is True
    pending = waiting["result"]["pending_approvals"]
    assert len(pending) >= 2
    assert waiting["result"]["risk_top_10"]
    assert waiting["findings"]
    assert all(finding["verified"] for finding in waiting["findings"])
    assert all(finding["evidence"] for finding in waiting["findings"])

    first = pending[0]["approval_id"]
    second = pending[1]["approval_id"]
    approved = approve_action(first, "approved")
    assert approved["result"]["email_sent"] is True
    rejected = approve_action(second, "rejected")
    assert rejected["result"]["status"] == "rejected"

    again = approve_action(first, "approved")
    assert again["result"]["message"].startswith("Already sent")

    log = get_log(job_id)
    sent = [event for event in log["result"]["events"] if event["type"] == "chase_sent"]
    assert len(sent) == 1
    assert sent[0]["payload"]["approval_id"] == first

    server_module._job_stores.clear()
    restored = get_state(job_id)
    assert restored["result"]["current_day"] == 14
    assert len(restored["result"]["items"]) == 40
    assert chase_sent_after(job_id) == 1

    later = advance_clock(job_id, days=1)
    assert later["result"]["actions"]["emails_sent"] == 0
    assert chase_sent_after(job_id) == 1


def test_refuses_a_job_it_was_not_built_for(tmp_path):
    _reset(tmp_path)
    from engine.server import start_job

    refused = start_job("Design a site logo")
    assert refused["result"]["status"] == "refused"
    assert refused["needs_human"] is True
    assert refused["confidence"] == 0.0


def test_unseen_project_is_a_different_file(tmp_path):
    _reset(tmp_path)
    from engine.server import get_state, start_job

    sample = start_job("Chase late submittals", project_dir="sample_data")
    unseen = start_job("Chase late purchase orders", project_dir="sample_projects/unseen")
    sample_due = get_state(sample["result"]["job_id"])["result"]["items"]["I001"]["due_day"]
    unseen_due = get_state(unseen["result"]["job_id"])["result"]["items"]["I001"]["due_day"]
    assert sample["result"]["items_count"] == 40
    assert unseen["result"]["items_count"] == 40
    assert sample_due != unseen_due


def test_inferred_risk_is_not_full_confidence(tmp_path):
    _reset(tmp_path)
    from engine.server import advance_clock, start_job

    created = start_job("Chase late submittals and rank schedule risk")
    report = advance_clock(created["result"]["job_id"], days=14)
    inferred = [row for row in report["result"]["risk_top_10"] if row["confidence"] < 1]
    assert inferred
    assert report["confidence"] == 0.6
    assert "inferred" in report["findings"][0]["claim"]


def chase_sent_after(job_id: str) -> int:
    from engine.server import get_log

    log = get_log(job_id)
    return sum(1 for event in log["result"]["events"] if event["type"] == "chase_sent")
