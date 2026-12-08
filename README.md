# Unattended Week

Durable construction procurement & schedule-risk agent for **Track 01, Challenge 1.3 (*Work that takes days, not minutes*)** of the Kaya AI Grand Challenge (Students division).

**Team:** Heet Panchal, Mehul Parakh, and Pranav Magarde — IIT Gandhinagar  
**Repository:** https://github.com/mehu2807-a11y/kayaai  
**Presentation:** [`deck/Unattended_Week_showcase.pptx`](deck/Unattended_Week_showcase.pptx) (7-slide showcase)

## Supported Jobs & Capabilities

Accepts plain-English construction workflows, holds open jobs in SQLite across simulated weeks and restarts, requires human sign-off before any irreversible action, verifies every claim against immutable project files, and blocks prompt-injection and data-exfiltration attempts:

- `expedite_procurement`: Tracks late submittals and purchase orders across simulated days (`> 7d` late, `3d` cooldown, `2` unanswered chases → escalation), classifies vendor replies, recalculates slip and critical-path impact, and holds drafted emails until approved.
- `schedule_risk_audit`: Read-only critical-path and 9-feature logistic schedule-risk audit (`0` outbound emails).
- `order_procurement` (`request_order` / `place_order`): Approval-gated rush/replacement ordering plus item completion tracking (`complete_item`) and cascade duration updates.
- `rfi_tracking`: Multi-day RFI follow-up and schedule-risk tracking.
- Out-of-scope and malformed inputs (`Design a site logo`, `Delete all purchase orders`, invalid or cyclic DAGs) are refused cleanly with `needs_human=true` before creating any database state.

Every MCP tool returns one typed response envelope: `result`, `findings`, `confidence`, `needs_human`, `needs_human_reason`, `model`, `cost_usd`, `latency_ms`.

## Safety, Durability & Security Architecture

- **Human Approval Gates (`G1`):** `send_email` and `place_order` remain paused (`needs_human=true`) until explicit `approve_action` sign-off. Rejected actions never execute, and `AUTO_APPROVE_IN_TESTS` is force-disabled in server runtime (`IS_SERVER_RUNTIME=true`).
- **Transactional Outbox & Idempotency (`G2`):** Per-job WAL SQLite [`EventStore`](engine/events.py) with SHA-256 + HMAC-SHA-256 hash chaining (`verify_chain`), unique `(job_id, type, idem_key)` indexes, startup crash reconciliation (`Outbox.reconcile_on_startup`, `_reconcile_chase_events`), and `MockMailServerAdapter` / `HTTPMockMailClient` stop duplicate emails and orders across crashes and restarts.
- **Ground-Truth Isolation & Quote Grounding (`G3`, `G4`):** Production code strips sealed `ground_truth`. Findings require verbatim verified quotes from project files (`world.json`, `schedule.json`) or logged vendor replies; unconfirmed dates use conservative inferred `confidence = 0.6` (`0.0` if source verification fails).
- **Security & Guardrail Layer:**
  - Hybrid 21-cue + trained 3,500-feature L2 logistic prompt-injection classifier ([`engine/security.py`](engine/security.py), [`engine/security_weights.json`](engine/security_weights.json)) with Unicode homoglyph/zero-width folding, spaced-letter collapse, and recursive Base64/Hex normalization.
  - Full DLP scanner (AWS keys, private keys, Luhn-validated payment cards, IBANs, labeled bank accounts, spoken digits).
  - Persistent cross-turn `SessionSecurityState` taint tracking blocking `auto-approve-test` on untrusted sessions and hard-blocking secret/IBAN egress in [`engine/outbox.py`](engine/outbox.py).
  - Hot-reloaded YAML policy bundles ([`policies/expediter.yaml`](policies/expediter.yaml)) and persistent SQLite `auth_jti` JWT replay protection.
  - Secret-scrubbed, HMAC-signed specialist audit log ([`engine/audit.py`](engine/audit.py)) and `kaya-audit` CLI (`verify`, `view`, `export`).

## Repository Layout

```text
engine/             Event store, simulated clock, projections, policy, approval gate,
                    outbox, risk & NLP models, security/DLP guardrails, audit CLI, MCP server
policies/           Hot-reloaded declarative YAML policy bundles (expediter.yaml)
data_gen/           Synthetic project generator, vendor simulator, SQLite + HTTP mock mail
sample_data/        Seed-42 construction world & schedule fixture (40 items, 60 activities)
sample_projects/    Held-out fixtures: unseen (seed 99), commercial_tower (seed 101),
                    and real_psplib_works (PSPLIB j1201 + GIT WORKS procurement)
scripts/            Out-of-sample evaluation, feature ablation, tuning & real-dataset benchmarks
chaos/              Subprocess crash-recovery, transient tool failure & replay verification
tests/              170 unit, integration, security, FastMCP & HTTP mail tests
deck/               Presentation decks (Unattended_Week_showcase.pptx, Unattended_Week_pitch_deck.pptx)
demo.py             15-day end-to-end walkthrough with approval, replay check & restart recovery
```

## Requirements & Setup

Python 3.11+ required (`USE_FAKE_LLM=true` by default — **no external API key required**).

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -e .
copy .env.example .env
```

*(On Windows PowerShell, if execution policy blocks `Activate.ps1`, run `.venv` executables directly without activating: `.\.venv\Scripts\python.exe ...` and `.\.venv\Scripts\kaya-audit.exe ...`.)*

## Run, Verify & Test (PowerShell)

```powershell
# 1. 15-day interactive simulation + restart recovery + HMAC verification
.\.venv\Scripts\python.exe demo.py

# 2. Verify and view the tamper-evident audit & event chains
.\.venv\Scripts\kaya-audit.exe verify data\demo\audit.jsonl
.\.venv\Scripts\kaya-audit.exe verify data\demo\job-000001.db --job-id job-000001
.\.venv\Scripts\kaya-audit.exe view data\demo\audit.jsonl

# 3. Real public dataset benchmarks (PSPLIB, GIT WORKS, Enron, deepset)
.\.venv\Scripts\python.exe scripts\evaluate_real_data.py

# 4. Synthetic feature ablation & hyperparameter tuning + Chaos validation
.\.venv\Scripts\python.exe scripts\evaluate_and_tune.py
.\.venv\Scripts\python.exe -m chaos.run --runs 30 --seed 42

# 5. Full test suite (170 tests) & MCP server
.\.venv\Scripts\python.exe -m pytest tests -q
.\.venv\Scripts\python.exe -m engine.server
```

Set `MCP_TRANSPORT=stdio` for stdio MCP transport, or run multi-container HTTP mock mail via `docker compose up`. Outputs and logs are saved under `data/` (`data/demo/` for `demo.py`) and `chaos/results.csv`.

## MCP Tools & CLI

| Interface | Purpose |
|---|---|
| `start_job(job_text, project_dir)` | Validate job intent & DAG schema, open durable job from `project_dir/world.json` |
| `advance_clock(job_id, days)` | Step simulated clock, read/scan replies, escalate 2-strike items, draft chases, rank risk |
| `approve_action(approval_id, decision)` | Execute approved `send_email`/`place_order` once or record rejection |
| `get_state(job_id)` | Return reconstructed state, pending approvals (with `taint_warnings`), and item risk scores |
| `get_log(job_id)` | Return hash/HMAC-chained SQLite event history and `chain_verified` status |
| `get_pm_report(job_id)` | Generate executive PM digest, source-verified findings, and audit trail view |
| `request_order(job_id, item_id, quantity, notes)` | Submit an approval-gated `place_order` request |
| `complete_item(job_id, item_id)` | Mark an item completed and recompute downstream schedule duration |
| `kaya-audit verify \| view \| export` | Verify HMAC/hash chain, render PM view, or export JSON |

## Models, Verified Results & Cost

| Component | Implementation | Cost / Run | Verified Benchmarks & Reliability |
|---|---|---|---|
| Policy, Clock, Outbox, CPM | `deterministic-policy-v1` | \$0.00 | `91 ms` job open; `30/30` Chaos crash/replay runs passed (`0` duplicates, `0` approval violations); `170/170` pytest cases pass |
| Schedule Risk Scorer | 9-feature logistic model (`RiskModelConfig`, incl. `float_overrun`) | \$0.00 | Held-out synthetic (`N=800`): `ROC-AUC = 1.0`, `PR-AUC = 1.0`, `NDCG@5 = 1.0`, `Brier = 0.0001`, `LogLoss = 0.0050` · Real `PSPLIB j1201` (`122` tasks) + `GIT WORKS` (`60` tenders): `ROC-AUC = 1.0`, `Brier = 0.0013`, `726.5 ms` E2E, `100%` findings verified |
| Reply NLP Classifier | Feature-weighted softmax (`fake-llm-v1`, optional live LLM via `USE_FAKE_LLM=false`, `FAST_MODEL`, `API_KEY`) | \$0.00 (`fake-llm-v1`) | Dev (`24`) & held-out (`12`): `Accuracy = 1.0`, `Macro-F1 = 1.0` · Real Enron emails (`399` train + `200` test): `0.0%` false date confirmations |
| Security & Injection Guard | Hybrid 21-cue + 3,500-feat L2 LogReg + DLP + cross-turn taint | \$0.00 | Construction test (`10`): `F1 = 1.0` · Real `deepset/prompt-injections` (`116` test): `Precision = 1.0`, `Recall = 0.6333` (`5.4x` vs expanded rules `0.1167`), `F1 = 0.7755`, `Accuracy = 0.8103`, `0` FP (`1/200` on Enron) |

## Specialist Workflow & Clean Handoffs

1. **Intake & Schema Validator ([`engine/intake.py`](engine/intake.py), [`data_gen/make_world.py`](data_gen/make_world.py)):** Routes plain-English requests into 4 supported workflows, rejects off-domain traps, and validates acyclic DAGs before creating any database state.
2. **Input Security & Taint Guard ([`engine/security.py`](engine/security.py)):** Normalizes untrusted vendor text, scores prompt injections (21 rules + L2 logistic weights), detects DLP secrets/cards/IBANs, and persists session taint.
3. **Vendor Reply NLP Reader ([`engine/reader.py`](engine/reader.py), [`engine/quote_verifier.py`](engine/quote_verifier.py)):** Classifies replies (`confirmed_date`, `tentative`, `refusal`, `unrelated`), catches walk-backs, and updates commitments only when the supporting quote verifies against source text.
4. **Policy & Schedule Risk Specialists ([`engine/policy.py`](engine/policy.py), [`engine/risk.py`](engine/risk.py), [`engine/policy_bundle.py`](engine/policy_bundle.py)):** Evaluates YAML policy rules, lateness/cooldown/2-strike escalation rules, CPM float, downstream blast radius, and cascade completion delay.
5. **Approval Gate & Transactional Outbox ([`engine/approval.py`](engine/approval.py), [`engine/outbox.py`](engine/outbox.py)):** Holds `send_email` and `place_order` behind human sign-off, enforces rate limits and confused-deputy taint checks, guarantees at-most-once delivery, and feeds `get_pm_report` and `kaya-audit`.

## Data Sources, Citations & Dataset Construction

**No confidential or client-private data is used.** All datasets come from our deterministic synthetic generator or cited public benchmarks (full details in [`data/public_benchmarks/SOURCES.md`](data/public_benchmarks/SOURCES.md) and [`scripts/evaluate_real_data.py`](scripts/evaluate_real_data.py)):

- **Synthetic Construction Worlds (`make_world.py`, `vendors.py`):** Deterministic generator using fictional vendors on `.example`, multi-path CPM schedules, and 5 scripted vendor behaviors across dev splits (`seeds 10..19`) and held-out fixtures (`sample_data` seed 42, `sample_projects/unseen` seed 99, `sample_projects/commercial_tower` seed 101). Sealed `ground_truth.json` is never read by runtime code.
- **`PSPLIB j1201_1.json` (OR-Library / [timotheehenry/PSPLIB_parser](https://raw.githubusercontent.com/timotheehenry/PSPLIB_parser/main/data/j1201_1.json)) + [`iteshxt/GIT-Procurement-Dataset`](https://huggingface.co/datasets/iteshxt/GIT-Procurement-Dataset):** Filtered public `WORKS` / CPV `45*` procurement tenders (`60` contracts) mapped onto the 122-activity PSPLIB precedence network inside `sample_projects/real_psplib_works/`.
- **[`deepset/prompt-injections`](https://huggingface.co/datasets/deepset/prompt-injections):** Official `546` train / `116` held-out test prompts used to train (`train`) and evaluate (`test`) the security injection classifier.
- **[`SetFit/enron_spam`](https://huggingface.co/datasets/SetFit/enron_spam):** Public Enron emails (`399` train / `200` test) used for benign corporate negative calibration and false-confirmation testing.
