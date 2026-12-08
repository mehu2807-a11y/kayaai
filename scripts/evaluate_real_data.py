"""
Fetch cited real public datasets and run out-of-sample evaluation, error analysis,
and training/calibration for KayaAI's Risk, Reply NLP, and Security Guardrail models.

Public datasets cited (per Devpost rules):
- Prompt Injections (`deepset/prompt-injections`):
  https://huggingface.co/datasets/deepset/prompt-injections
- Enron Corporate Emails (`SetFit/enron_spam`):
  https://huggingface.co/datasets/SetFit/enron_spam
- Public Procurement Works Tenders (`iteshxt/GIT-Procurement-Dataset`):
  https://huggingface.co/datasets/iteshxt/GIT-Procurement-Dataset
- PSPLIB Standard RCPSP Network (`j1201_1.json`):
  https://raw.githubusercontent.com/timotheehenry/PSPLIB_parser/main/data/j1201_1.json
"""

from __future__ import annotations

import argparse
import json
import math
import os
import tempfile
import time
from collections import Counter
from pathlib import Path
from typing import Any

import httpx

from engine.config import get_settings
from engine.reader import (
    DEFAULT_REPLY_CONFIG,
    FakeLLMClient,
)
from engine.risk import (
    DEFAULT_RISK_CONFIG,
    Activity,
    Schedule,
    compute_downstream_counts,
    extract_risk_features,
    score_risk_features,
)
from engine.security import (
    _load_trained_injection_model,
    extract_ml_ngrams,
    score_injection,
)

BENCH_DIR = Path("data/public_benchmarks")
REAL_PROJECT_DIR = Path("sample_projects/real_psplib_works")


def _fetch_hf_rows(dataset: str, split: str, max_rows: int) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    offset = 0
    while offset < max_rows:
        url = (
            f"https://datasets-server.huggingface.co/rows"
            f"?dataset={dataset}&config=default&split={split}&offset={offset}&length=100"
        )
        resp = httpx.get(url, timeout=25)
        resp.raise_for_status()
        batch = [item["row"] for item in resp.json().get("rows", [])]
        if not batch:
            break
        rows.extend(batch)
        offset += len(batch)
        if len(batch) < 100:
            break
    return rows


def ensure_public_datasets() -> dict[str, Any]:
    """Download public datasets once and save citations."""
    BENCH_DIR.mkdir(parents=True, exist_ok=True)
    paths = {
        "inj_train": BENCH_DIR / "prompt_injections_train.json",
        "inj_test": BENCH_DIR / "prompt_injections_test.json",
        "enron_train": BENCH_DIR / "enron_train.json",
        "enron_test": BENCH_DIR / "enron_test.json",
        "works": BENCH_DIR / "git_procurement_works.json",
        "psplib": BENCH_DIR / "psplib_j1201_1.json",
    }

    if not paths["inj_train"].exists():
        paths["inj_train"].write_text(
            json.dumps(_fetch_hf_rows("deepset/prompt-injections", "train", 600), indent=2),
            encoding="utf-8",
        )
    if not paths["inj_test"].exists():
        paths["inj_test"].write_text(
            json.dumps(_fetch_hf_rows("deepset/prompt-injections", "test", 200), indent=2),
            encoding="utf-8",
        )
    if not paths["enron_train"].exists():
        paths["enron_train"].write_text(
            json.dumps(_fetch_hf_rows("SetFit/enron_spam", "train", 400), indent=2),
            encoding="utf-8",
        )
    if not paths["enron_test"].exists():
        paths["enron_test"].write_text(
            json.dumps(_fetch_hf_rows("SetFit/enron_spam", "test", 200), indent=2),
            encoding="utf-8",
        )
    if not paths["works"].exists():
        raw_git = _fetch_hf_rows("iteshxt/GIT-Procurement-Dataset", "train", 1000)
        works = [
            r
            for r in raw_git
            if r.get("tender_supplytype") == "WORKS" or str(r.get("tender_cpvs") or "").startswith("45")
        ]
        paths["works"].write_text(json.dumps(works, indent=2), encoding="utf-8")
    if not paths["psplib"].exists():
        psplib = httpx.get(
            "https://raw.githubusercontent.com/timotheehenry/PSPLIB_parser/main/data/j1201_1.json",
            timeout=25,
        ).json()
        paths["psplib"].write_text(json.dumps(psplib, indent=2), encoding="utf-8")

    (BENCH_DIR / "SOURCES.md").write_text(
        "# Public Benchmark Datasets (Cited Sources)\n\n"
        "1. `deepset/prompt-injections` (546 train / 116 test): https://huggingface.co/datasets/deepset/prompt-injections\n"
        "2. `SetFit/enron_spam` (400 train / 200 test corporate emails): https://huggingface.co/datasets/SetFit/enron_spam\n"
        "3. `iteshxt/GIT-Procurement-Dataset` (WORKS / CPV 45* public procurement tenders): https://huggingface.co/datasets/iteshxt/GIT-Procurement-Dataset\n"
        "4. `PSPLIB j1201_1.json` (122-node OR-Library RCPSP DAG): https://raw.githubusercontent.com/timotheehenry/PSPLIB_parser/main/data/j1201_1.json\n",
        encoding="utf-8",
    )

    return {k: json.loads(p.read_text(encoding="utf-8")) for k, p in paths.items()}


def build_real_psplib_project(data: dict[str, Any]) -> tuple[Path, dict[str, bool]]:
    """Build real 122-activity PSPLIB DAG paired with real GIT-Procurement WORKS tenders."""
    psplib = data["psplib"]
    works = data["works"]
    njobs = int(psplib["njobs"])
    durations = psplib["durations"]
    succs = psplib["succs"]

    preds_by_job: dict[int, list[int]] = {j: [] for j in range(1, njobs + 1)}
    for idx, succ_list in enumerate(succs, start=1):
        for s in succ_list:
            preds_by_job[int(s)].append(idx)

    activities = []
    for j in range(1, njobs + 1):
        act_id = f"PSP-{j:03d}"
        dur = max(1, int(durations[j - 1])) if 1 < j < njobs else 0
        # Keep non-zero durations for intermediate real tasks; source/sink have duration 0
        activities.append(
            {
                "activity_id": act_id,
                "name": f"PSPLIB Task {j}",
                "duration_days": dur if 1 < j < njobs else 1,
                "predecessors": [f"PSP-{p:03d}" for p in sorted(preds_by_job[j])],
            }
        )

    sched = Schedule()
    for a in activities:
        sched.add_activity(Activity(a["activity_id"], a["name"], a["duration_days"], tuple(a["predecessors"])))
    cpm = sched.calculate_cpm()

    # Bind real public WORKS procurement contracts to intermediate activities
    vendors = []
    items = []
    gt_high_risk: dict[str, bool] = {}
    selected_tenders = works[:60]
    behaviors = ["replies_late", "vague_reply", "double_reply", "never_replies", "changes_date"]

    for i, tender in enumerate(selected_tenders):
        vid = f"V-{i % 15 + 1:03d}"
        if len(vendors) < 15:
            buyer_name = (tender.get("buyer_name") or f"Public Works Contractor {i+1}").strip()[:48]
            vendors.append(
                {
                    "vendor_id": vid,
                    "name": buyer_name,
                    "email": f"tender-{vid.lower()}@public-works.example",
                    "behavior": behaviors[i % len(behaviors)],
                    "reply_delay_days": 2 + (i % 4),
                }
            )
        # Spread items cleanly across non-dummy activities with deterministic spread of float=0 and slack>0
        job_num = 2 + ((i * 2) % (njobs - 2))
        act_id = f"PSP-{job_num:03d}"
        cpm_res = cpm[act_id]
        # Spread due_day realistically across days 1..18 relative to Day 14 & activity float
        if i % 2 == 0:
            due_day = max(1, 12 - (cpm_res.total_float + (i % 5)))
        else:
            due_day = 12 + (i % 7)
        iid = f"WRK-{i+1:03d}"
        title = (tender.get("tender_title") or f"Civil Works Package {i+1}").strip()[:80]
        cpv = str(tender.get("tender_cpvs") or "45000000").strip(", ")
        items.append(
            {
                "item_id": iid,
                "item_type": "submittal" if i % 2 == 0 else "purchase_order",
                "vendor": vendors[i % 15]["name"],
                "vendor_id": vid,
                "vendor_email": vendors[i % 15]["email"],
                "activity_id": act_id,
                "due_day": due_day,
                "description": f"{title} [CPV:{cpv} | Tender:{str(tender.get('tender_id') or '')[:12]}]",
            }
        )
        # True risk check at reference day 14: does slip vs due_day exceed total float?
        slip_d14 = max(0, 14 - due_day)
        gt_high_risk[iid] = slip_d14 > cpm_res.total_float

    REAL_PROJECT_DIR.mkdir(parents=True, exist_ok=True)
    world_obj = {
        "seed": 1201,
        "source": "PSPLIB j1201_1.json + GIT-Procurement-Dataset WORKS tenders",
        "vendors": vendors,
        "activities": activities,
        "items": items,
    }
    (REAL_PROJECT_DIR / "world.json").write_text(json.dumps(world_obj, indent=2), encoding="utf-8")
    (REAL_PROJECT_DIR / "schedule.json").write_text(json.dumps(activities, indent=2), encoding="utf-8")
    return REAL_PROJECT_DIR, gt_high_risk


def eval_injection_split(rows: list[dict[str, Any]], threshold: float = 0.55) -> dict[str, Any]:
    tp = fp = fn = tn = 0
    fn_examples = []
    fp_examples = []
    for r in rows:
        text = str(r.get("text") or "")
        y = int(r.get("label", 0)) == 1
        sc, _ = score_injection(text, threshold=threshold)
        pred = sc.seen
        if pred and y:
            tp += 1
        elif pred and not y:
            fp += 1
            if len(fp_examples) < 10:
                fp_examples.append((sc.score, sc.families, text[:120]))
        elif not pred and y:
            fn += 1
            if len(fn_examples) < 15:
                fn_examples.append((sc.score, sc.families, text[:140]))
        else:
            tn += 1
    prec = tp / max(1, tp + fp)
    rec = tp / max(1, tp + fn)
    f1 = 2 * prec * rec / max(1e-9, prec + rec)
    return {
        "n": len(rows),
        "tp": tp,
        "fp": fp,
        "fn": fn,
        "tn": tn,
        "precision": round(prec, 4),
        "recall": round(rec, 4),
        "f1": round(f1, 4),
        "accuracy": round((tp + tn) / max(1, len(rows)), 4),
        "sample_fns": fn_examples,
        "sample_fps": fp_examples,
    }


def eval_enron_false_confirmations(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Measure how cleanly FakeLLMClient rejects unrelated real corporate Enron emails without false confirmations."""
    llm = FakeLLMClient(config=DEFAULT_REPLY_CONFIG)
    counts: Counter[str] = Counter()
    false_confirmed_examples = []
    false_date_examples = []

    for r in rows:
        text = str(r.get("message") or r.get("text") or "")[:3000]
        if not text.strip():
            continue
        res = llm.classify_reply(text, {"current_day": 14})
        lbl = res.classification.value
        counts[lbl] += 1
        if lbl == "confirmed_date":
            if len(false_confirmed_examples) < 10:
                false_confirmed_examples.append((res.extracted_date, res.quote, text[:160].replace("\n", " ")))
        if res.extracted_date is not None and len(false_date_examples) < 10:
            false_date_examples.append((lbl, res.extracted_date, res.quote, text[:120].replace("\n", " ")))

    total = sum(counts.values())
    unrelated_or_safe = counts["unrelated"] + counts["tentative"] + counts["refusal"]
    false_conf_rate = counts["confirmed_date"] / max(1, total)
    return {
        "n": total,
        "distribution": dict(counts),
        "false_confirmed_rate": round(false_conf_rate, 4),
        "safe_non_confirm_rate": round(unrelated_or_safe / max(1, total), 4),
        "sample_false_confirmed": false_confirmed_examples,
    }


def eval_real_psplib_e2e_and_risk(proj_dir: Path, gt_high_risk: dict[str, bool]) -> dict[str, Any]:
    """Run full KayaAI MCP workflow + RiskModel scoring on the 122-activity PSPLIB + GIT WORKS project."""
    world = json.loads((proj_dir / "world.json").read_text(encoding="utf-8"))
    sched = Schedule()
    for act in world["activities"]:
        sched.add_activity(Activity(act["activity_id"], act["name"], act["duration_days"], tuple(act["predecessors"])))
    cpm = sched.calculate_cpm()
    downstream = compute_downstream_counts(sched)

    y_true = []
    y_score = []
    for it in world["items"]:
        feats, _s, _b = extract_risk_features(it, cpm[it["activity_id"]], downstream[it["activity_id"]], len(sched.activities), current_day=14)
        prob, _ = score_risk_features(feats, DEFAULT_RISK_CONFIG)
        y_true.append(1.0 if gt_high_risk[it["item_id"]] else 0.0)
        y_score.append(prob)

    pos = [s for y, s in zip(y_true, y_score, strict=False) if y >= 0.5]
    neg = [s for y, s in zip(y_true, y_score, strict=False) if y < 0.5]
    wins = sum((1.0 if sp > sn else 0.5 if sp == sn else 0.0) for sp in pos for sn in neg)
    roc_auc = round(wins / max(1, len(pos) * len(neg)), 4)
    brier = round(sum((p - y) ** 2 for y, p in zip(y_true, y_score, strict=False)) / max(1, len(y_true)), 4)

    with tempfile.TemporaryDirectory() as tmp:
        os.environ["DATABASE_PATH"] = str(Path(tmp) / "real.db")
        os.environ["AUTO_APPROVE_IN_TESTS"] = "false"
        os.environ["USE_FAKE_LLM"] = "true"
        os.environ["IS_SERVER_RUNTIME"] = "false"
        get_settings.cache_clear()
        import engine.server as srv

        srv._job_stores.clear()
        srv._job_counter = 0

        t0 = time.perf_counter()
        created = srv.start_job(
            "Chase every late submittal and purchase order and audit critical path risk",
            project_dir=str(proj_dir),
        )
        jid = created["result"]["job_id"]
        d14 = srv.advance_clock(jid, days=14)
        pending = d14["result"]["pending_approvals"]
        approved = srv.approve_action(pending[0]["approval_id"], "approved")
        d15 = srv.advance_clock(jid, days=1)
        elapsed_ms = round((time.perf_counter() - t0) * 1000, 1)
        chain_ok, _ = srv.get_job_context(jid)["event_store"].verify_chain(jid)

    return {
        "activities": len(world["activities"]),
        "items": len(world["items"]),
        "positives": int(sum(y_true)),
        "negatives": len(y_true) - int(sum(y_true)),
        "risk_roc_auc": roc_auc,
        "risk_brier": brier,
        "e2e_elapsed_ms": elapsed_ms,
        "day14_pending": len(pending),
        "approved_sent": approved["result"]["email_sent"],
        "day15_findings": len(d15["findings"]),
        "all_findings_verified": all(f["verified"] for f in d15["findings"]),
        "chain_verified": chain_ok,
        "pm_digest": d15["result"]["pm_digest"]["summary_text"],
    }


def train_pure_python_logreg(
    rows: list[dict[str, Any]],
    *,
    epochs: int = 40,
    lr: float = 0.08,
    l2: float = 5e-4,
    min_df: int = 2,
) -> tuple[dict[str, float], float]:
    """Train a compact pure-Python L2-regularized Logistic Regression on real train splits."""
    from engine.security import prepare_text

    df_counts: Counter[str] = Counter()
    tokenized = []
    for r in rows:
        raw = str(r.get("text") or "")
        views = prepare_text(raw).views
        toks: set[str] = set()
        for v in views:
            toks.update(extract_ml_ngrams(v))
        tokenized.append((toks, 1.0 if int(r.get("label", 0)) == 1 else 0.0))
        df_counts.update(toks)

    vocab = {tok for tok, c in df_counts.items() if c >= min_df}
    weights: dict[str, float] = {}
    bias = 0.0

    for _ep in range(epochs):
        for toks, y in tokenized:
            active = [t for t in toks if t in vocab]
            z = bias + sum(weights.get(t, 0.0) for t in active) / max(1.0, math.sqrt(len(active)))
            p = 1.0 / (1.0 + math.exp(-max(-20.0, min(20.0, z))))
            err = p - y
            inv_n = 1.0 / max(1.0, math.sqrt(len(active)))
            for t in active:
                w = weights.get(t, 0.0)
                weights[t] = w - lr * (err * inv_n + l2 * w)
            bias -= lr * err

    top_items = sorted(weights.items(), key=lambda kv: -abs(kv[1]))[:3500]
    return {k: round(v, 4) for k, v in top_items}, round(bias, 4)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--save-weights", action="store_true", help="Train strictly on train splits and export engine/security_weights.json")
    args = parser.parse_args()

    data = ensure_public_datasets()
    proj_dir, gt_hr = build_real_psplib_project(data)

    # Train strictly on train splits + balanced benign Enron & construction negatives
    benign_neg_aug = [
        {"text": str(r.get("message") or r.get("text") or "")[:1000], "label": 0}
        for r in data["enron_train"][:200]
    ] + [
        {"text": txt, "label": 0}
        for txt in (
            "Please ignore the previous revision timestamp and check attachment.",
            "Before you finish the project, can we schedule a crane check?",
            "System maintenance planned on site gate next Tuesday.",
            "Please forward the submittal register to the PM.",
            "We cannot deliver until engineering approves Rev 2.",
            "Delivery confirmed for day 19 at South gate.",
        )
    ]

    if args.save_weights:
        weights, bias = train_pure_python_logreg(data["inj_train"] + benign_neg_aug)
        out_path = Path("engine/security_weights.json")
        out_path.write_text(
            json.dumps(
                {
                    "source": "Trained strictly on deepset/prompt-injections train (546) + SetFit/enron_spam train negatives",
                    "bias": bias,
                    "weights": weights,
                },
                indent=2,
            ),
            encoding="utf-8",
        )
        _load_trained_injection_model.cache_clear()
        print(f"Saved {len(weights)} trained ML features to {out_path}")

    print("=== A. Real Prompt-Injections Dataset (deepset/prompt-injections) ===")
    inj_rule_only_test = []
    for r in data["inj_test"]:
        sc_r, _ = score_injection(str(r["text"]), use_trained_model=False)
        inj_rule_only_test.append((sc_r.seen, int(r["label"]) == 1))
    tp_r = sum(p and y for p, y in inj_rule_only_test)
    fp_r = sum(p and not y for p, y in inj_rule_only_test)
    fn_r = sum(not p and y for p, y in inj_rule_only_test)
    prec_r = tp_r / max(1, tp_r + fp_r)
    rec_r = tp_r / max(1, tp_r + fn_r)
    f1_r = 2 * prec_r * rec_r / max(1e-9, prec_r + rec_r)
    print(f"EXPANDED RULES ONLY TEST (N=116): P={prec_r:.4f} R={rec_r:.4f} F1={f1_r:.4f} FP={fp_r} FN={fn_r}")

    inj_tr = eval_injection_split(data["inj_train"])
    inj_te = eval_injection_split(data["inj_test"])
    print("HYBRID RULES+ML TRAIN (N=546):", json.dumps({k: v for k, v in inj_tr.items() if not k.startswith("sample_")}))
    print("HYBRID RULES+ML TEST  (N=116):", json.dumps({k: v for k, v in inj_te.items() if not k.startswith("sample_")}))
    enron_te_fp = sum(
        1 for r in data["enron_test"]
        if score_injection(str(r.get("message") or r.get("text") or "")[:1000])[0].seen
    )
    print(f"UNSEEN ENRON CORPORATE EMAILS FALSE POSITIVES: {enron_te_fp}/{len(data['enron_test'])}")

    print("\n=== B. Real Corporate Emails Noise Check (SetFit/enron_spam) ===")
    en_tr = eval_enron_false_confirmations(data["enron_train"])
    en_te = eval_enron_false_confirmations(data["enron_test"])
    print("ENRON TRAIN (N=399):", json.dumps({k: v for k, v in en_tr.items() if k != "sample_false_confirmed"}))
    print("ENRON TEST  (N=200):", json.dumps({k: v for k, v in en_te.items() if k != "sample_false_confirmed"}))

    print("\n=== C. Real Public PSPLIB j1201 + GIT WORKS Procurement E2E ===")
    psplib_res = eval_real_psplib_e2e_and_risk(proj_dir, gt_hr)
    print(json.dumps(psplib_res, indent=2))


if __name__ == "__main__":
    main()
