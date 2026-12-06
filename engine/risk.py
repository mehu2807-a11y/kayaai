"""
Critical Path Method (CPM) calculations and schedule risk ranking.

All CPM calculations are deterministic - no LLM involvement.
"""

from __future__ import annotations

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
        errors = []

        # Check for invalid references
        for act_id, act in self.activities.items():
            for pred_id in act.predecessors:
                if pred_id not in self.activities:
                    errors.append(f"Activity {act_id} has invalid predecessor: {pred_id}")

        # Check for cycles
        visited = set()
        rec_stack = set()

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
            if act_id not in visited:
                if has_cycle(act_id):
                    errors.append(f"Cycle detected involving activity: {act_id}")

        return errors

    def calculate_cpm(self) -> dict[str, CPMResult]:
        """
        Calculate CPM for all activities.

        Returns dict mapping activity_id to CPMResult.
        Raises ValueError if schedule is invalid.
        """
        errors = self.validate()
        if errors:
            raise ValueError(f"Invalid schedule: {'; '.join(errors)}")

        # Topological sort
        in_degree = {act_id: 0 for act_id in self.activities}
        for act in self.activities.values():
            for pred_id in act.predecessors:
                if pred_id in self.activities:
                    in_degree[act.activity_id] += 1

        # Kahn's algorithm
        queue = [act_id for act_id, deg in in_degree.items() if deg == 0]
        topo_order = []

        while queue:
            act_id = queue.pop(0)
            topo_order.append(act_id)

            for other_id, other_act in self.activities.items():
                if act_id in other_act.predecessors:
                    in_degree[other_id] -= 1
                    if in_degree[other_id] == 0:
                        queue.append(other_id)

        if len(topo_order) != len(self.activities):
            raise ValueError("Schedule contains a cycle")

        # Forward pass: earliest start and finish
        es: dict[str, int] = {}
        ef: dict[str, int] = {}

        for act_id in topo_order:
            act = self.activities[act_id]
            if not act.predecessors:
                es[act_id] = 0
            else:
                es[act_id] = max(ef.get(pred_id, 0) for pred_id in act.predecessors)
            ef[act_id] = es[act_id] + act.duration_days

        # Project duration
        project_duration = max(ef.values()) if ef else 0

        # Backward pass: latest start and finish
        lf: dict[str, int] = {}
        ls: dict[str, int] = {}

        # Build successor map
        successors: dict[str, list[str]] = {act_id: [] for act_id in self.activities}
        for act in self.activities.values():
            for pred_id in act.predecessors:
                if pred_id in successors:
                    successors[pred_id].append(act.activity_id)

        # For backward pass, terminal activities (no successors) get latest_finish = project_duration
        # This applies to ALL terminal activities, not just the critical path
        for act_id in reversed(topo_order):
            act = self.activities[act_id]
            if not successors[act_id]:
                # Terminal activity - latest finish is project duration
                lf[act_id] = project_duration
            else:
                # Non-terminal - latest finish is min of successors' latest start
                lf[act_id] = min(ls.get(succ_id, project_duration) for succ_id in successors[act_id])
            ls[act_id] = lf[act_id] - act.duration_days

        # Calculate float and criticality
        results = {}
        for act_id in self.activities:
            total_float = ls[act_id] - es[act_id]
            results[act_id] = CPMResult(
                activity_id=act_id,
                earliest_start=es[act_id],
                earliest_finish=ef[act_id],
                latest_start=ls[act_id],
                latest_finish=lf[act_id],
                total_float=total_float,
                is_critical=(total_float == 0)
            )

        return results


@dataclass(frozen=True)
class RiskItem:
    """An item with schedule risk assessment."""
    item_id: str
    item_type: str
    vendor: str
    activity_id: str
    expected_slip: int
    available_float: int
    risk_classification: str  # "high", "medium", "low"
    reason: str
    evidence: dict


def classify_risk(expected_slip: int, available_float: int) -> str:
    """Classify risk based on expected slip vs available float."""
    if expected_slip > available_float:
        return "high"
    elif expected_slip > 0:
        return "medium"
    else:
        return "low"


def rank_items_by_risk(
    items: list[dict],
    cpm_results: dict[str, CPMResult],
    current_day: int
) -> list[RiskItem]:
    """
    Rank items by schedule risk.

    Risk rule: item is high risk if expected_slip > activity_float.
    Expected slip comes from current verified item state.
    """
    risk_items = []

    for item in items:
        activity_id = item.get("activity_id")
        if activity_id not in cpm_results:
            continue

        cpm = cpm_results[activity_id]

        # Calculate expected slip
        committed_day = item.get("current_committed_day")
        due_day = item.get("due_day", 0)

        if committed_day is not None:
            # Slip = committed day - original due day
            expected_slip = max(0, committed_day - due_day)
        else:
            # No commitment - slip is current lateness
            expected_slip = max(0, current_day - due_day)

        available_float = cpm.total_float

        classification = classify_risk(expected_slip, available_float)

        # Build reason
        if classification == "high":
            reason = f"Expected slip ({expected_slip}d) exceeds available float ({available_float}d) - critical path impact"
        elif classification == "medium":
            reason = f"Expected slip ({expected_slip}d) within available float ({available_float}d) but requires monitoring"
        else:
            reason = f"No slip expected - on track"

        risk_items.append(RiskItem(
            item_id=item.get("item_id"),
            item_type=item.get("item_type"),
            vendor=item.get("vendor"),
            activity_id=activity_id,
            expected_slip=expected_slip,
            available_float=available_float,
            risk_classification=classification,
            reason=reason,
            evidence={
                "due_day": due_day,
                "committed_day": committed_day,
                "current_day": current_day,
                "activity_earliest_finish": cpm.earliest_finish,
                "activity_latest_finish": cpm.latest_finish,
            }
        ))

    # Sort by risk classification (high first), then by expected_slip descending
    risk_order = {"high": 0, "medium": 1, "low": 2}
    risk_items.sort(key=lambda x: (risk_order[x.risk_classification], -x.expected_slip, x.item_id))

    return risk_items


def get_top_10_risk_items(risk_items: list[RiskItem]) -> list[RiskItem]:
    """Return top 10 items by risk."""
    return risk_items[:10]