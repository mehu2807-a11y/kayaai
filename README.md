# Unattended Week

**Kaya AI Grand Challenge · Track 01, challenge 1.3 · Students division**

A project engineer says: “Chase every submittal and purchase order more than a week late, update the log as vendors reply, and tell me which ones put the schedule at risk.”

Unattended Week keeps that job open across simulated days. It drafts the chase emails, waits for a person before anything is sent, logs every step, and picks the same job back up after a restart. Schedule risk is critical-path math, and every line cites the project file it came from.

This is an agent Amber can call. It is an MCP server. It returns JSON.

## What a run looks like

On the synthetic project (seed 42, 40 items, 60 activities):

1. Jump to day 14. **35 chase emails are drafted. Zero are sent.**
2. Approve one vendor and reject the next. **One email is in the log.**
3. Approve the same email again. **Still one email.**
4. Wipe the process memory. The job is still on day 14, with the same 40 items and the same sent email.
5. Move to day 15. The approved vendor is not emailed again. If that vendor replies, the commitment is written into the log and the risk list is recalculated.
6. The report lists the late items whose slip is longer than their schedule float. Each finding quotes `sample_data/world.json` and `sample_data/schedule.json`.

Record `python demo.py` for the video. The whole run takes a few seconds.

## Setup

Python 3.11 or newer.

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -e .
copy .env.example .env
python demo.py
```

No API key is required. Chase decisions, the clock, approvals, and the risk ranking do not call a model.

Start the MCP server for Amber:

```powershell
python -m engine.server
```

That serves HTTP on port 8000. Set `MCP_TRANSPORT=stdio` if you want stdio instead.

Tests:

```powershell
python -m pytest tests -q
```

143 tests cover the envelope, the chase rules, the approval gate, crash-style outbox recovery, and the submission path above.

## MCP tools

| Tool | What it does |
|---|---|
| `start_job(job_text)` | Opens a durable job from the plain-English request |
| `advance_clock(job_id, days)` | Moves simulated time, drafts chases, applies replies, refreshes risk |
| `approve_action(approval_id, decision)` | `approved` sends that one email. `rejected` sends nothing. Repeating an approval does not send again |
| `get_state(job_id)` | Rebuilds the job from the event log, including emails still waiting |
| `get_log(job_id)` | Returns every event in order |

Every tool returns the same JSON envelope: `result`, `findings`, `confidence`, `needs_human`, `needs_human_reason`, `model`, `cost_usd`, `latency_ms`.

`needs_human` is true while chase emails are waiting. Those emails are not sent until `approve_action`.

## Models, cost, time

| Piece | What runs | Cost | Time |
|---|---|---|---|
| Chase policy, clock, approvals, idempotency, critical path | `deterministic-policy-v1` (Python) | $0 | Opening the job is under half a second on a laptop. A clock step is faster |
| Vendor-reply labels | `fake-llm-v1`, a quote-checked classifier | $0 | Local |

A reply is accepted only when the quoted words are in the reply. “Targeting next week, subject to approval” stays tentative and does not move the delivery date. A date that is not in the text is not used.

To use a hosted model for reply wording only, set `USE_FAKE_LLM=false`, `FAST_MODEL`, and `API_KEY` in `.env`. The policy engine still decides what is late, what is risky, and what may be sent. Do not put a key in the repo.

## Data

The project is synthetic and regenerated from seed 42 by `python -m data_gen.make_world --seed 42 --output sample_data`.

- 20 fictional suppliers, all on `.example` addresses
- 40 submittals and purchase orders
- 60 schedule activities
- Five scripted reply styles: late, vague, two replies, silent, and a changed date

`sample_data/world.json` and `sample_data/schedule.json` are the public files the findings quote. The generator can also write a sealed `ground_truth.json` for scoring. That file is not an input to the agent. Nothing here is a real company’s document.

## Rules this entry follows

- A person approves `send_email` before it happens. `place_order` is in the same gate.
- Every action and every approval is an event in SQLite.
- Restarting the process rebuilds the job from that log and does not send the same email twice.
- Risk findings quote the item row and the schedule activity. If a quote cannot be found, confidence drops to 0 and the result is handed back to a person.
- Supplier names, dates, and model numbers in the sample are generated. They are not claimed to be real products.

## Record the 5-minute video

Run `python demo.py` full screen and talk over these beats. Keep it under 5 minutes.

1. Read the job sentence.
2. Point at “35 chase emails” and “Emails sent: 0”.
3. Approve Quarry Concrete. Reject Ironwharf Steel, who never replies.
4. Approve Quarry again and show the log still has one chase.
5. Show the restart: same job, same day, same sent email.
6. Day 15: Quarry confirms day 10, and no second email goes out.
7. Scroll the risk list and open one quote in `sample_data/world.json`.

## Slides

`deck/Unattended_Week_pitch_deck.pptx`

Team:

- Heet Panchal, IIT Gandhinagar
- Mehul Parakh, IIT Gandhinagar

## Submission

- Track: **01 — Amber General Intelligence**
- Challenge: **1.3 — Work that takes days, not minutes**
- Division: **Students**
- Repo: this folder
- Demo: the video of `python demo.py`
- Deck: `deck/Unattended_Week_pitch_deck.pptx`
