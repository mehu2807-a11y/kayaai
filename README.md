# Unattended Week

Durable expediting agent for construction procurement. It accepts a job in plain language, keeps that job open across simulated days, and returns structured JSON.

Track 01, challenge 1.3, of the Kaya AI Grand Challenge. Students division.

Heet Panchal and Mehul Parakh, IIT Gandhinagar.

https://github.com/mehu2807-a11y/kayaai

## Job

Input:

> Chase every submittal and purchase order more than a week late, update the log as vendors reply, and tell me which ones put the schedule at risk.

Output:

- Chase emails, sent only after an explicit approval
- An updated log of vendor replies and commitments
- A schedule-risk report with a quote for every finding
- The full event history, so the same job can be resumed after a restart

Another agent calls it over MCP. Every tool returns one envelope: `result`, `findings`, `confidence`, `needs_human`, `needs_human_reason`, `model`, `cost_usd`, `latency_ms`.

## Behavior

An item is chased only when it is more than 7 simulated days late, at most once every 3 days, and at most twice without an answer. A third chase is not sent. The item is escalated.

`send_email` and `place_order` wait for approval. A rejection sends nothing. Approving the same action again does not send a second email.

Time comes from the event log. State is rebuilt by replaying that log. The outbox records an intent and a result, and will not perform a completed send a second time.

Schedule risk is critical-path float compared with expected slip. High risk means the slip is longer than the float on that activity. A finding is returned only when its quote is present in the cited file. If a quote cannot be found, confidence is 0 and `needs_human` is true.

Vendor replies are labeled `confirmed_date`, `tentative`, `refusal`, or `unrelated`. The label is kept only when the supporting quote occurs in the reply. A tentative reply does not move the delivery date.

A risk finding quotes the item row and the schedule activity. Confidence is 1.0 when a vendor reply states the date. Confidence is 0.6 when no vendor date is on file and the slip is inferred from the due date and the current day. A missing quote sets confidence to 0 and `needs_human` to true.

A request that is not a submittal or purchase-order chase is refused. No job is opened.

On the included project (seed 42), day 14 produces 35 drafted chase emails and sends none. One approval sends one email. The following day does not send that email again.

## Layout

```
engine/            Job runtime: log, clock, policy, approval, outbox, risk, MCP server
data_gen/          Synthetic project generator and vendor simulator
sample_data/       Seed-42 world and schedule cited by the demo
sample_projects/   A second project, seed 99, used only when passed in
tests/             Unit, integration, and end-to-end tests
chaos/             Failure harness for crash and replay
deck/              Pitch deck, Unattended_Week_pitch_deck.pptx
demo.py            Scripted run of one job from day 0 to day 15
```

## Requirements

Python 3.11 or newer. No API key is required.

## Install

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -e .
copy .env.example .env
```

## Run

```powershell
python demo.py
python -m pytest tests -q
python -m engine.server
```

The server listens on port 8000. Set `MCP_TRANSPORT=stdio` to use stdio instead of HTTP.

Docker:

```powershell
docker compose up
```

## MCP tools

| Tool | Purpose |
|---|---|
| `start_job(job_text, project_dir)` | Open a durable job from `project_dir/world.json`. The default directory is `sample_data` |
| `advance_clock(job_id, days)` | Advance simulated time, draft chases, apply replies, refresh risk |
| `approve_action(approval_id, decision)` | `approved` sends that email once. `rejected` sends nothing |
| `get_state(job_id)` | Rebuild current state, including approvals still waiting |
| `get_log(job_id)` | Return the event log in order |

`needs_human` is true while chase emails are waiting for a decision.

## Models and cost

| Component | Implementation | Cost |
|---|---|---|
| Chase policy, clock, approvals, outbox, critical path | `deterministic-policy-v1` | $0 |
| Reply labels | `fake-llm-v1`, quote-checked | $0 |

Opening a job takes under half a second on a laptop. A clock step is shorter.

A hosted model can classify reply wording only. Set `USE_FAKE_LLM=false`, `FAST_MODEL`, and `API_KEY`. Policy, risk, and approval stay in Python. The key is read from the environment.

## Data

The sample project is generated, not taken from a client and not scraped.

```powershell
python -m data_gen.make_world --seed 42 --output sample_data
```

Seed 42 produces 20 fictional companies on the `.example` domain, 40 submittals and purchase orders, and 60 schedule activities. Thirty activities form the critical path. Two shorter paths carry float, so a late item on those paths is not marked critical. Vendor replies follow one of five scripts: late, vague, two replies, no reply, or a changed date.

`sample_data` is seed 42. `sample_projects/unseen` is seed 99 and is not referenced by the demo. Pass either directory as `project_dir`.

Findings quote that directory's `world.json` and `schedule.json`. The generator can also write `ground_truth.json` for scoring. That file is not read by the agent.
