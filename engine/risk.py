"""
Critical Path Method (CPM) calculations, DAG feature engineering, and risk scoring.

All CPM calculations and risk models are deterministic - no LLM involvement.
"""

from __future__ import annotations

import math
from collections import deque
from dataclasses import dataclass, field
from typing import Optional


@dataclass(frozen=True)
class Activity:
    """A schedule activity."""

    activity_id: str
    name: str
    duration_days: int
    predecessors: tuple[str, ...] = ()


@dataclass
class CPMResult:
    """Result of CPM calculation for an activity."""

    activity_id: str
    earliest_start: int
    earliest_finish: int
    latest_start: int
    latest_finish: int
    total_float: int
    is_critical: bool


@dataclass
class Schedule:
    """A project schedule with activities and dependencies."""

    activities: dict[str, Activity] = field(default_factory=dict)

    def add_activity(self, activity: Activity) -> None:
        self.activities[activity.activity_id] = activity

    def validate(self) -> list[str]:
        """Validate the schedule. Returns list of errors."""
        errors: list[str] = []

        for act_id, act in self.activities.items():
            for pred_id in act.predecessors:
                if pred_id not in self.activities:
                    errors.append(f"Activity {act_id} has invalid predecessor: {pred_id}")

        visited: set[str] = set()
        rec_stack: set[str] = set()

        def has_cycle(act_id: str) -> bool:
            if act_id in rec_stack:
                return True
            if act_id in visited:
                return False
            visited.add(act_id)
            rec_stack.add(act_id)
            for pred_id in self.activities[act_id].predecessors:
                if pred_id in self.activities and has_cycle(pred_id):
                    return True
            rec_stack.remove(act_id)
            return False

        for act_id in self.activities:
            if act_id not in visited and has_cycle(act_id):
                errors.append(f"Cycle detected involving activity: {act_id}")

        return errors

    def calculate_cpm(self) -> dict[str, CPMResult]:
        """Calculate CPM for all activities in O(V + E)."""
        errors = self.validate()
        if errors:
            raise ValueError(f"Invalid schedule: {'; '.join(errors)}")

        successors: dict[str, list[str]] = {act_id: [] for act_id in self.activities}
        in_degree: dict[str, int] = {act_id: 0 for act_id in self.activities}
        for act in self.activities.values():
            for pred_id in act.predecessors:
                if pred_id in self.activities:
                    in_degree[act.activity_id] += 1
                    successors[pred_id].append(act.activity_id)

        queue: deque[str] = deque(act_id for act_id, deg in in_degree.items() if deg == 0)
        topo_order: list[str] = []

        while queue:
            act_id = queue.popleft()
            topo_order.append(act_id)
            for succ_id in successors[act_id]:
                in_degree[succ_id] -= 1
                if in_degree[succ_id] == 0:
                    queue.append(succ_id)

        if len(topo_order) != len(self.activities):
            raise ValueError("Schedule contains a cycle")

        es: dict[str, int] = {}
        ef: dict[str, int] = {}
        for act_id in topo_order:
            act = self.activities[act_id]
            es[act_id] = max((ef[p] for p in act.predecessors), default=0)
            ef[act_id] = es[act_id] + act.duration_days

        project_duration = max(ef.values(), default=0)

        lf: dict[str, int] = {}
        ls: dict[str, int] = {}
        for act_id in reversed(topo_order):
            act = self.activities[act_id]
            if not successors[act_id]:
                lf[act_id] = project_duration
            else:
                lf[act_id] = min(ls[succ_id] for succ_id in successors[act_id])
            ls[act_id] = lf[act_id] - act.duration_days

        return {
            act_id: CPMResult(
                activity_id=act_id,
                earliest_start=es[act_id],
                earliest_finish=ef[act_id],
                latest_start=ls[act_id],
                latest_finish=lf[act_id],
                total_float=ls[act_id] - es[act_id],
                is_critical=(ls[act_id] - es[act_id] == 0),
            )
            for act_id in self.activities
        }


def compute_downstream_counts(schedule: Schedule) -> dict[str, int]:
    """Compute transitive downstream successor counts (blast radius) for every activity."""
    successors: dict[str, list[str]] = {act_id: [] for act_id in schedule.activities}
    for act in schedule.activities.values():
        for pred_id in act.predecessors:
            if pred_id in successors:
                successors[pred_id].append(act.activity_id)

    counts: dict[str, int] = {}
    for act_id in schedule.activities:
        seen: set[str] = set()
        queue: deque[str] = deque(successors[act_id])
        while queue:
            cur = queue.popleft()
            if cur in seen:
                continue
            seen.add(cur)
            queue.extend(successors[cur])
        counts[act_id] = len(seen)
    return counts


@dataclass(frozen=True)
class RiskModelConfig:
    """Tunable weights for the deterministic logistic schedule-risk probability model."""

    w_float_deficit: float = 6.0
    w_float_overrun: float = 4.2
    w_slack_util: float = 2.8
    w_blast_radius: float = 0.2
    w_critical_path: float = 2.6
    w_broken_commitment: float = 0.2
    w_unanswered: float = 0.15
    w_uncertainty: float = 0.15
    w_item_type: float = 0.1
    bias: float = -4.6


DEFAULT_RISK_CONFIG = RiskModelConfig()


def extract_risk_features(
    item: dict,
    cpm: CPMResult,
    downstream_count: int,
    total_activities: int,
    current_day: int,
    *,
    accrue_past_commitments: bool = False,
) -> tuple[dict[str, float], int, bool]:
    """Extract normalized domain features for an item + schedule activity."""
    committed_day = item.get("current_committed_day")
    due_day = int(item.get("due_day", 0))
    status = str(item.get("status", "pending"))
    broken_commitment = bool(committed_day is not None and committed_day < current_day and status != "completed")

    if committed_day is not None:
        if accrue_past_commitments and broken_commitment:
            expected_slip = max(0, current_day - due_day)
        else:
            expected_slip = max(0, int(committed_day) - due_day)
    else:
        expected_slip = max(0, current_day - due_day)

    available_float = cpm.total_float
    float_deficit = max(0, expected_slip - available_float)
    unanswered = float(item.get("unanswered_chases", item.get("chase_count", 0)) or 0)
    item_type = str(item.get("item_type", ""))
    type_weight = 1.0 if item_type == "submittal" else (0.85 if item_type == "purchase_order" else 0.75)

    features = {
        "float_deficit": round(min(1.0, float_deficit / 14.0), 4),
        "float_overrun": 1.0 if float_deficit > 0 else 0.0,
        "slack_utilization": round(min(1.0, expected_slip / max(1, available_float + 1)), 4),
        "downstream_blast_radius": round(downstream_count / max(1, total_activities - 1), 4),
        "is_critical_path": 1.0 if cpm.is_critical else 0.0,
        "broken_commitment": 1.0 if broken_commitment else 0.0,
        "unanswered_ratio": round(min(1.0, unanswered / 2.0), 4),
        "uncertainty_penalty": 1.0 if committed_day is None else 0.0,
        "item_type_criticality": type_weight,
    }
    return features, expected_slip, broken_commitment


def score_risk_features(
    features: dict[str, float],
    config: RiskModelConfig = DEFAULT_RISK_CONFIG,
    *,
    disabled_features: set[str] | None = None,
) -> tuple[float, dict[str, float]]:
    """Compute calibrated logistic risk probability in [0, 1] and per-feature contributions."""
    skip = disabled_features or set()
    weights = {
        "float_deficit": config.w_float_deficit,
        "float_overrun": config.w_float_overrun,
        "slack_utilization": config.w_slack_util,
        "downstream_blast_radius": config.w_blast_radius,
        "is_critical_path": config.w_critical_path,
        "broken_commitment": config.w_broken_commitment,
        "unanswered_ratio": config.w_unanswered,
        "uncertainty_penalty": config.w_uncertainty,
        "item_type_criticality": config.w_item_type,
    }
    contributions: dict[str, float] = {}
    logit = config.bias
    for name, weight in weights.items():
        if name in skip:
            contributions[name] = 0.0
            continue
        contrib = round(weight * features.get(name, 0.0), 4)
        contributions[name] = contrib
        logit += contrib
    prob = 1.0 / (1.0 + math.exp(-max(-30.0, min(30.0, logit))))
    return round(prob, 4), contributions


@dataclass(frozen=True)
class RiskItem:
    """An item with schedule risk assessment and feature explanations."""

    item_id: str
    item_type: str
    vendor: str
    activity_id: str
    expected_slip: int
    available_float: int
    risk_classification: str  # "high", "medium", "low"
    reason: str
    evidence: dict
    risk_score: float = 0.0
    features: dict[str, float] = field(default_factory=dict)
    feature_contributions: dict[str, float] = field(default_factory=dict)


def classify_risk(expected_slip: int, available_float: int) -> str:
    """Classify risk based on expected slip vs available float."""
    if expected_slip > available_float:
        return "high"
    if expected_slip > 0:
        return "medium"
    return "low"


def find_missing_activity_items(
    items: list[dict], cpm_results: dict[str, CPMResult]
) -> list[dict]:
    """Identify procurement items whose activity_id is missing from the schedule."""
    return [item for item in items if item.get("activity_id") not in cpm_results]


def compute_cascade_project_delay(
    items: list[dict], schedule: Schedule, current_day: int
) -> tuple[int, int]:
    """Return (baseline_project_duration, delayed_project_duration) accounting for item slips."""
    baseline = schedule.calculate_cpm()
    base_dur = max((r.earliest_finish for r in baseline.values()), default=0)

    act_slip: dict[str, int] = {}
    for item in items:
        act_id = item.get("activity_id")
        if act_id not in baseline:
            continue
        committed = item.get("current_committed_day")
        due_day = item.get("due_day", 0)
        if committed is not None:
            slip = max(0, max(committed, current_day) - due_day)
        else:
            slip = max(0, current_day - due_day)
        act_slip[act_id] = max(act_slip.get(act_id, 0), slip)

    delayed_schedule = Schedule()
    for act_id, act in schedule.activities.items():
        delayed_schedule.add_activity(
            Activity(
                activity_id=act.activity_id,
                name=act.name,
                duration_days=act.duration_days + act_slip.get(act_id, 0),
                predecessors=act.predecessors,
            )
        )
    delayed = delayed_schedule.calculate_cpm()
    delayed_dur = max((r.earliest_finish for r in delayed.values()), default=0)
    return base_dur, delayed_dur


def rank_items_by_risk(
    items: list[dict],
    cpm_results: dict[str, CPMResult],
    current_day: int,
    *,
    accrue_past_commitments: bool = False,
    downstream_counts: Optional[dict[str, int]] = None,
    risk_config: RiskModelConfig = DEFAULT_RISK_CONFIG,
    use_feature_scoring: bool = False,
    disabled_features: set[str] | None = None,
) -> list[RiskItem]:
    """Rank items by schedule risk and compute calibrated feature-based risk_score."""
    risk_items: list[RiskItem] = []
    total_activities = max(1, len(cpm_results))

    for item in items:
        activity_id = item.get("activity_id")
        if activity_id not in cpm_results:
            continue

        cpm = cpm_results[activity_id]
        ds_count = (downstream_counts or {}).get(activity_id, 0)
        features, expected_slip, broken_commitment = extract_risk_features(
            item,
            cpm,
            ds_count,
            total_activities,
            current_day,
            accrue_past_commitments=accrue_past_commitments,
        )
        risk_score, contribs = score_risk_features(
            features, config=risk_config, disabled_features=disabled_features
        )
        available_float = cpm.total_float
        classification = classify_risk(expected_slip, available_float)

        if classification == "high":
            reason = (
                f"Expected slip ({expected_slip}d) exceeds available float ({available_float}d) - "
                "critical path impact"
            )
        elif classification == "medium":
            reason = (
                f"Expected slip ({expected_slip}d) within available float ({available_float}d) "
                "but requires monitoring"
            )
        else:
            reason = "No slip expected - on track"

        risk_items.append(
            RiskItem(
                item_id=item.get("item_id"),
                item_type=item.get("item_type"),
                vendor=item.get("vendor"),
                activity_id=activity_id,
                expected_slip=expected_slip,
                available_float=available_float,
                risk_classification=classification,
                reason=reason,
                evidence={
                    "due_day": item.get("due_day", 0),
                    "committed_day": item.get("current_committed_day"),
                    "current_day": current_day,
                    "broken_commitment": broken_commitment,
                    "downstream_activities": ds_count,
                    "activity_earliest_start": cpm.earliest_start,
                    "activity_latest_start": cpm.latest_start,
                    "activity_earliest_finish": cpm.earliest_finish,
                    "activity_latest_finish": cpm.latest_finish,
                },
                risk_score=risk_score,
                features=features,
                feature_contributions=contribs,
            )
        )

    risk_order = {"high": 0, "medium": 1, "low": 2}
    if use_feature_scoring:
        risk_items.sort(key=lambda x: (-x.risk_score, risk_order[x.risk_classification], -x.expected_slip, x.item_id))
    else:
        risk_items.sort(key=lambda x: (risk_order[x.risk_classification], -x.expected_slip, x.item_id))
    return risk_items


def get_top_10_risk_items(risk_items: list[RiskItem]) -> list[RiskItem]:
    """Return top 10 items by risk."""
    return risk_items[:10]
