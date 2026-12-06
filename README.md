# Unattended Week

**A durable construction-procurement and schedule-risk agent** for **Track 01, Challenge 1.3 — “Work that takes days, not minutes”** of the Kaya AI Grand Challenge (Students division).

**Team:** Heet Panchal and Mehul Parakh · IIT Gandhinagar

---

## Overview

Unattended Week accepts plain-English construction workflows and manages them across simulated days and process restarts. It preserves durable job state, gates irreversible actions behind human approval, verifies evidence against immutable project files, and defends against prompt-injection and data-exfiltration attempts.

### Supported workflows

| Workflow | What it does |
|---|---|
| `expedite_procurement` | Follows up on late submittals and purchase orders across days. Items more than 7 days late become eligible for a chase; chases have a 3-day cooldown, and 2 unanswered chases trigger escalation. The agent reads vendor replies, tracks schedule slip, and drafts chase emails for human approval. |
| `schedule_risk_audit` | Performs a read-only critical-path and logistics schedule-risk audit. It sends **zero outbound emails**. |
| `order_procurement` | Supports `request_order` and `place_order` for approval-gated material ordering, with downstream completion updates through `complete_item`. |
| `rfi_tracking` | Tracks RFIs, follows up across simulated days, and monitors associated risks. |

Out-of-scope requests (such as “Plan a mountain expedition” or “Delete all purchase orders”) and malformed or cyclic dependency graphs are rejected before any database state is created.

Every MCP tool returns a unified response envelope:

`result`, `findings`, `confidence`, `needs_human`, `needs_human_reason`, `model`, `cost_usd`, and `latency_ms`.

---

## Safety, durability, and security

### Human approval gates (G1)

`send_email` and `place_order` actions remain pending until an explicit `approve_action` decision. Rejected actions are never executed.

### Transactional outbox and idempotency (G2)

- SQLite event storage uses SHA-256 and HMAC-SHA-256 hash-chained events, verified by `verify_chain`.
- A uniqueness constraint on `(job_id, type, idem_key)` prevents duplicate work.
- `MockMailServerAdapter` and `HTTPMockMailClient` support at-most-once email execution across crashes and restarts.

### Ground-truth isolation and quote grounding (G3, G4)

- Production code strips `ground_truth` from runtime inputs.
- Evidence quotes in findings are checked against immutable project files.
- Inferred schedule slip without vendor confirmation is assigned a conservative confidence of `0.6`.

### Security and guardrails

- **Prompt-injection detection:** A hybrid 21-family classifier and trained L2 logistic scorer in `engine/security.py` and `engine/security_weights.json`. It includes Unicode homoglyph and zero-width normalization, spaced-letter collapse, and recursive Base64, hex, and URL decoding.
- **Data-loss prevention (DLP):** Scans for AWS keys, private keys, Luhn-validated payment cards, IBANs, labeled bank accounts, and spoken digits.
- **Cross-turn taint tracking:** `SessionSecurityState` blocks `auto-approve-test` on confused-deputy sessions and hard-blocks secret or IBAN egress in [`engine/outbox.py`](engine/outbox.py).
- **Policy enforcement:** Hot-reloaded YAML policies, including [`policies/expediter.yaml`](policies/expediter.yaml), and persistent SQLite `auth_jti` JWT replay protection.
- **Auditability:** Signed, append-only PM audit log in [`engine/audit.py`](engine/audit.py), with the `kaya-audit` CLI for verification, viewing, and export.

---

## Repository layout

```text
engine/             Event store, simulated clock, projections, policy, approvals,
                    outbox, feature-based risk and NLP models, security, audit CLI,
                    and MCP server
policies/           Hot-reloaded declarative YAML policy bundles
                    (including expediter.yaml)
data_gen/           Synthetic project generator, vendor simulator, SQLite and
                    HTTP mock mail
sample_data/        Seed-42 world and schedule fixture
sample_projects/    Held-out fixtures: unseen (seed 99) and commercial_tower
                    (seed 101)
scripts/            Out-of-sample evaluation, feature ablation, and tuning
chaos/              30-run crash-recovery and replay-verification harness
tests/              170 unit, integration, security, FastMCP, and HTTP mail tests
demo.py             End-to-end Day 0 to Day 15 walkthrough with restart recovery
```

---

## Requirements and installation

- Python 3.11 or newer
- No API key required for the default configuration (`USE_FAKE_LLM=true`)

Run these commands in **Windows PowerShell** from the repository directory:

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -e .
copy .env.example .env
```

---

## Run, verify, and audit

```powershell
# Run the end-to-end walkthrough
python demo.py

# Run the test suite
python -m pytest tests -q

# Evaluate and tune the models
python scripts\evaluate_and_tune.py

# Run crash-recovery and replay checks
python -m chaos.run --runs 30

# Verify and inspect the audit log
kaya-audit verify data\demo\audit.jsonl
kaya-audit view data\demo\audit.jsonl

# Start the MCP server
python -m engine.server
```

Set `MCP_TRANSPORT=stdio` to use stdio MCP transport. For the multi-container HTTP mock-mail setup, run:

```powershell
docker compose up
```

---

## MCP tools and interfaces

| Tool | Purpose |
|---|---|
| `start_job(job_text, project_dir)` | Validates job intent and DAG schema, then opens a durable job using `project_dir/world.json`. |
| `advance_clock(job_id, days)` | Advances simulated time, reads and scans vendor replies, escalates two-strike items, drafts chases, and updates risk scores. |
| `approve_action(approval_id, decision)` | Executes an approved `send_email` or `place_order` action once, or marks it rejected. |
| `get_state(job_id)` | Returns current state, pending approvals (including `taint_warnings`), and item risk scores. |
| `get_log(job_id)` | Returns the tamper-evident SQLite event history in sequence order. |
| `get_pm_report(job_id)` | Generates an executive PM digest and verified audit-trail status. |
| `request_order(job_id, item_id, quantity, notes)` | Submits an approval-gated `place_order` request. |
| `complete_item(job_id, item_id)` | Marks an item complete and recomputes downstream schedule impact. |
| `kaya-audit verify`, `kaya-audit view`, `kaya-audit export` | Verifies the HMAC/hash chain, renders the PM view, or exports ECS JSON. |

---

## Models, evaluation, and cost

| Component | Implementation | Cost per run | Evaluation / latency |
|---|---|---:|---|
| Policy, clock, outbox, and CPM | `deterministic-policy-v1` | $0.00 | Approximately 52–331 ms per multi-day run. Chaos checks: **30/30** passes, with 0 duplicates and 0 policy violations. |
| Schedule-risk scorer | 9-feature logistic model (`RiskModelConfig`, including `float_overrun`) | $0.00 | Synthetic held-out set (`N=800`): ROC-AUC 1.0, PR-AUC 1.0, NDCG@5 1.0, Brier 0.0001, LogLoss 0.0050. Real PSPLIB j1201 and GIT WORKS data (122 tasks): ROC-AUC 1.0, Brier 0.0013. |
| Vendor-reply NLP classifier | Feature-weighted softmax (`fake-llm-v1`); optional live LLM via `USE_FAKE_LLM=false`, `FAST_MODEL`, and `API_KEY` | $0.00 with `fake-llm-v1` | Development (24) and held-out (12): accuracy 1.0 and macro-F1 1.0. Real Enron corpus (599 emails): 0.0% false confirmations. |
| Security and injection guard | Hybrid 21-family rules, L2 logistic classifier, DLP, and cross-turn taint tracking | $0.00 | Construction test (10): F1 1.0. `deepset/prompt-injections` held-out test (116): precision 1.0, recall 0.6333, F1 0.7755. |

*Metrics are reported from the project's evaluation runs and datasets; see the provenance and evaluation scripts below.*

---

## Specialist workflow and clean handoffs

Each stage delegates to a specialized module using typed data and the shared `MCPResponse` and SQLite event-log contract. Each specialist invocation is recorded in `audit.jsonl`.

1. **Intake and schema validation** — [`engine/intake.py`](engine/intake.py) and `data_gen/make_world.py` map plain-English requests to the four supported workflows, reject out-of-scope requests, and validate that dependency graphs are acyclic before opening a job.
2. **Input security and taint guard** — [`engine/security.py`](engine/security.py) normalizes untrusted vendor messages, scores prompt-injection attempts using 21 rule families and an L2 logistic classifier, scans for DLP-sensitive data, and records cross-turn taint.
3. **Vendor-reply NLP reader** — [`engine/reader.py`](engine/reader.py) and [`engine/quote_verifier.py`](engine/quote_verifier.py) classify replies as `confirmed_date`, `tentative`, `refusal`, or `unrelated`. Revised and relative dates are extracted only when their supporting quote is verified against source text.
4. **Policy and schedule-risk specialists** — [`engine/policy.py`](engine/policy.py), [`engine/risk.py`](engine/risk.py), and [`engine/policy_bundle.py`](engine/policy_bundle.py) evaluate YAML policy rules, lateness and cooldown thresholds, two-strike escalation, CPM float, downstream blast radius, and calibrated 9-feature risk probabilities.
5. **Approval gate and transactional outbox** — [`engine/approval.py`](engine/approval.py) and [`engine/outbox.py`](engine/outbox.py) hold `send_email` and `place_order` behind human sign-off, enforce simulated-clock rate limits and confused-deputy taint blocks, provide at-most-once execution, and feed `get_pm_report` and `kaya-audit`.

---

## Data sources and dataset construction

**No confidential or client-private data is used.** Data comes from the deterministic synthetic generator or the public datasets listed below. Full provenance and scripts are available in [`data/public_benchmarks/SOURCES.md`](data/public_benchmarks/SOURCES.md) and [`scripts/evaluate_real_data.py`](scripts/evaluate_real_data.py).

- **Synthetic construction worlds** — Generated by `make_world.py` and `vendors.py` with fictional `.example` vendors, multi-path CPM schedules, and five scripted vendor-response profiles. Independent development splits use seeds `10`–`19`; held-out fixtures use seed `42` (`sample_data`), seed `99` (`sample_projects/unseen`), and seed `101` (`sample_projects/commercial_tower`). Runtime agent code does not read `ground_truth`.
- **PSPLIB j1201 and GIT Procurement Dataset** — [`j1201_1.json`](https://raw.githubusercontent.com/timotheehenry/PSPLIB_parser/main/data/j1201_1.json) and [`iteshxt/GIT-Procurement-Dataset`](https://huggingface.co/datasets/iteshxt/GIT-Procurement-Dataset). Public `WORKS` / CPV `45*` construction procurement tenders (60 contracts) are filtered and mapped onto the 122-activity PSPLIB precedence network. Successors (`succs`) are inverted into predecessors in `sample_projects/real_psplib_works/`.
- **Prompt-injection dataset** — [`deepset/prompt-injections`](https://huggingface.co/datasets/deepset/prompt-injections). The 546 training and 116 held-out test prompts are used to train and evaluate the security classifier.
- **Enron email dataset** — [`SetFit/enron_spam`](https://huggingface.co/datasets/SetFit/enron_spam). Public Enron emails (399 training and 200 test examples) are used as benign corporate-noise training negatives and for out-of-sample false-confirmation testing.

---

## Configuration notes

- `USE_FAKE_LLM=true` is the default and requires no API key.
- Set `USE_FAKE_LLM=false` and configure `FAST_MODEL` and `API_KEY` to use a live LLM backend.
- Set `MCP_TRANSPORT=stdio` for stdio MCP transport.
- Use `docker compose up` for the multi-container HTTP mock-mail configuration.
