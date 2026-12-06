# Unattended Week

Durable construction procurement & schedule-risk agent for **Track 01, Challenge 1.3 (*Work that takes days, not minutes*)** of the Kaya AI Grand Challenge (Students division).

Heet Panchal and Mehul Parakh, IIT Gandhinagar.

## Supported Jobs & Capabilities

Accepts plain-English construction workflows, preserves durable state across simulated days and restarts, gates irreversible actions behind human sign-off, verifies every quote against immutable project files, and protects against prompt-injection and data-exfiltration attacks:

- `expedite_procurement`: Chase late submittals and purchase orders across days (`> 7d` late, `3d` cooldown, `2` unanswered chases → escalation), read vendor replies, track schedule slip, and draft human-approved chase emails.
- `schedule_risk_audit`: Read-only critical-path + logistic schedule risk audit (0 outbound emails).
- `order_procurement` (`request_order` / `place_order`): Approval-gated material ordering + completion cascade updates (`complete_item`).
- `rfi_tracking`: Multi-day RFI follow-up & risk tracking.
- Rejects out-of-scope requests (`Plan a mountain expedition`, `Delete all purchase orders`) and malformed/cyclic DAGs before creating any database state.

Every MCP tool returns a unified envelope: `result`, `findings`, `confidence`, `needs_human`, `needs_human_reason`, `model`, `cost_usd`, `latency_ms`.

## Safety, Durability & Security Architecture

- **Human Approval Gates (`G1`):** `send_email` and `place_order` remain pending until explicit `approve_action` sign-off. Rejected actions never execute.
- **Transactional Outbox & Idempotency (`G2`):** SQLite SHA-256 + HMAC-SHA-256 hash-chained event store (`verify_chain`) + `(job_id, type, idem_key)` uniqueness + `MockMailServerAdapter` / `HTTPMockMailClient` guarantee zero duplicate sends across crashes and restarts.
- **Ground-Truth Isolation & Quote Grounding (`G3`, `G4`):** Production code strips `ground_truth`. Every finding's evidence quotes are verified against immutable project files; inferred slip without vendor confirmation receives conservative `confidence = 0.6`.
- **Security & Guardrail Layer:**
  - Hybrid 21-family prompt-injection classifier + trained L2 logistic scorer (`engine/security.py`, `engine/security_weights.json`) with Unicode homoglyph/zero-width folding, spaced-letter collapse, and recursive Base64/Hex/URL decoding.
  - Full DLP scanner (AWS keys, private keys, Luhn-validated cards, IBANs, labeled bank accounts, spoken digits).
  - Persistent cross-turn taint tracking (`SessionSecurityState`) blocking `auto-approve-test` on confused-deputy sessions and hard-blocking secret/IBAN egress in [outbox.py](engine/outbox.py).
  - Hot-reloaded YAML policies ([policies/expediter.yaml](policies/expediter.yaml)) and persistent SQLite `auth_jti` JWT replay protection.
  - Signed append-only PM audit log ([audit.py](engine/audit.py)) and `kaya-audit` CLI (`verify`, `view`, `export`).

## Layout

```text
engine/             Event store, simulated clock, projections, policy, approvals,
                    outbox, feature-based risk & NLP models, security, audit CLI, MCP server
policies/           Hot-reloaded declarative YAML policy bundles (expediter.yaml)
data_gen/           Synthetic project generator, vendor simulator, SQLite + HTTP mock mail
sample_data/        Seed-42 world & schedule fixture
sample_projects/    Held-out fixtures: unseen (seed 99) and commercial_tower (seed 101)
scripts/            Out-of-sample evaluation, feature ablation, and hyperparameter tuning
chaos/              30-run crash recovery & replay verification harness
tests/              170 unit, integration, security, FastMCP, and HTTP mail tests
demo.py             End-to-end walkthrough from Day 0 to Day 15 with restart recovery
```

## Requirements & Install

Python 3.11+ required. **No API key is needed** (`USE_FAKE_LLM=true` default).

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -e .
copy .env.example .env
```

## Run, Verify & Audit

```powershell
python demo.py
python -m pytest tests -q
python scripts\evaluate_and_tune.py
python -m chaos.run --runs 30
kaya-audit verify data\demo\audit.jsonl
kaya-audit view data\demo\audit.jsonl
python -m engine.server
```

Set `MCP_TRANSPORT=stdio` for stdio MCP transport, or run multi-container HTTP mock mail via `docker compose up`.

## MCP Tools & CLI

| Interface | Purpose |
|---|---|
| `start_job(job_text, project_dir)` | Validate job intent + DAG schema, open durable job from `project_dir/world.json` |
| `advance_clock(job_id, days)` | Step simulated clock, read/scan replies, escalate 2-strike items, draft chases, update risk scores |
| `approve_action(approval_id, decision)` | Execute approved `send_email`/`place_order` once or mark rejected |
| `get_state(job_id)` | Return current state, pending approvals (with `taint_warnings`), and item risk scores |
| `get_log(job_id)` | Return tamper-evident SQLite event history in sequence order |
| `get_pm_report(job_id)` | Generate executive PM digest and verified audit trail status |
| `request_order(job_id, item_id, quantity, notes)` | Submit an approval-gated `place_order` request |
| `complete_item(job_id, item_id)` | Mark an item completed and recompute downstream schedule impact |
| `kaya-audit verify \| view \| export` | Verify HMAC/hash chain, render PM view, or export ECS JSON |

## Models, Evaluation Metrics & Cost

| Component | Implementation | Cost / Run | Latency & Verified Accuracy |
|---|---|---|---|
| Policy, Clock, Outbox, CPM | `deterministic-policy-v1` | \$0.00 | ~`52–331 ms` per multi-day run; `30/30` Chaos passes (`0` dups, `0` violations) |
| Schedule Risk Scorer | 9-feature logistic model (`RiskModelConfig`, incl. `float_overrun`) | \$0.00 | Synthetic held-out (`N=800`): `ROC-AUC = 1.0`, `PR-AUC = 1.0`, `NDCG@5 = 1.0`, `Brier = 0.0001`, `LogLoss = 0.0050` · Real `PSPLIB j1201` + `GIT WORKS` (`122` tasks): `ROC-AUC = 1.0`, `Brier = 0.0013` |
| Reply NLP Classifier | Feature-weighted softmax (`fake-llm-v1`, optional live LLM via `USE_FAKE_LLM=false`, `FAST_MODEL`, `API_KEY`) | \$0.00 (`fake-llm-v1`) | Dev (`24`) & Held-out (`12`): `Accuracy = 1.0`, `Macro-F1 = 1.0` · Real Enron corpus (`599` emails): `0.0%` false confirmations |
| Security & Injection Guard | Hybrid 21-family + L2 Logistic Classifier + DLP + cross-turn taint | \$0.00 | Construction test (`10`): `F1 = 1.0` · Real `deepset/prompt-injections` (`116` test): `Precision = 1.0`, `Recall = 0.6333`, `F1 = 0.7755` |

## Specialist Workflow & Clean Handoffs

Each step delegates cleanly to a specialized module over typed data and the shared `MCPResponse` + SQLite event-log contract (each specialist invocation is recorded to `audit.jsonl`):

1. **Intake & Schema Validator (`engine/intake.py`, `data_gen/make_world.py`):** Maps plain-English requests into 4 supported workflows, rejects off-domain traps, and validates acyclic DAGs before opening a job.
2. **Input Security & Taint Guard (`engine/security.py`):** Normalizes untrusted vendor messages, scores prompt injections (21 rules + L2 logistic classifier), scans DLP secrets/cards/IBANs, and records cross-turn taint.
3. **Vendor Reply NLP Reader (`engine/reader.py`, `engine/quote_verifier.py`):** Classifies replies (`confirmed_date`, `tentative`, `refusal`, `unrelated`) and extracts revised/relative dates only if the exact supporting quote verifies against source text.
4. **Policy & Schedule Risk Specialists (`engine/policy.py`, `engine/risk.py`, `engine/policy_bundle.py`):** Evaluates YAML policy rules, lateness/cooldown/2-strike escalation thresholds, CPM float, downstream blast radius, and 9-feature calibrated risk probabilities.
5. **Approval Gate & Transactional Outbox (`engine/approval.py`, `engine/outbox.py`):** Holds `send_email` and `place_order` behind human sign-off, enforces simulated-clock rate limits and confused-deputy taint blocks, guarantees at-most-once execution, and feeds into `get_pm_report` and `kaya-audit`.

## Data Sources, Citations & Dataset Construction

**No confidential or client-private data is used.** All data comes from either our deterministic synthetic generator or explicitly cited public datasets (full provenance and scripts in [`data/public_benchmarks/SOURCES.md`](data/public_benchmarks/SOURCES.md) and [`scripts/evaluate_real_data.py`](scripts/evaluate_real_data.py)):

- **Synthetic Construction Worlds (`make_world.py`, `vendors.py`):** Generated deterministically with fictional vendors on the `.example` domain, multi-path CPM schedules, and 5 scripted vendor response profiles across independent dev splits (`seeds 10..19`) and held-out test fixtures (`sample_data` seed 42, `sample_projects/unseen` seed 99, `sample_projects/commercial_tower` seed 101). `ground_truth` is never read by runtime agent code.
- **`PSPLIB j1201_1.json` (OR-Library / [timotheehenry/PSPLIB_parser](https://raw.githubusercontent.com/timotheehenry/PSPLIB_parser/main/data/j1201_1.json)) + [`iteshxt/GIT-Procurement-Dataset`](https://huggingface.co/datasets/iteshxt/GIT-Procurement-Dataset):** Filtered public `WORKS` / CPV `45*` construction procurement tenders (`60` contracts) and bound them onto the 122-activity PSPLIB precedence network (inverted `succs` → `predecessors`) inside `sample_projects/real_psplib_works/`.
- **[`deepset/prompt-injections`](https://huggingface.co/datasets/deepset/prompt-injections):** Official `546` train / `116` held-out test prompts used strictly to train (`train`) and evaluate (`test`) our security classifier.
- **[`SetFit/enron_spam`](https://huggingface.co/datasets/SetFit/enron_spam):** Public Enron emails (`399` train / `200` test) used as benign corporate noise training negatives and out-of-sample false-confirmation testing.

#   k a y a a i  
 