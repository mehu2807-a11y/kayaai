"""Tests for CPM and Risk Ranking (M4)."""

import pytest
from engine.risk import (
    Activity,
    Schedule,
    CPMResult,
    classify_risk,
    rank_items_by_risk,
    get_top_10_risk_items,
    RiskItem,
)


class TestScheduleValidation:
    """Test schedule validation."""

    def test_valid_schedule(self):
        schedule = Schedule()
        schedule.add_activity(Activity("A", "A", 5, ()))
        schedule.add_activity(Activity("B", "B", 3, ("A",)))
        assert schedule.validate() == []

    def test_invalid_predecessor(self):
        schedule = Schedule()
        schedule.add_activity(Activity("A", "A", 5, ()))
        schedule.add_activity(Activity("B", "B", 3, ("MISSING",)))
        errors = schedule.validate()
        assert len(errors) > 0
        assert "invalid predecessor" in errors[0].lower()

    def test_cycle_detection(self):
        schedule = Schedule()
        schedule.add_activity(Activity("A", "A", 5, ("C",)))
        schedule.add_activity(Activity("B", "B", 3, ("A",)))
        schedule.add_activity(Activity("C", "C", 4, ("B",)))
        errors = schedule.validate()
        assert len(errors) > 0
        assert "cycle" in errors[0].lower()

    def test_zero_duration(self):
        schedule = Schedule()
        schedule.add_activity(Activity("A", "A", 0, ()))
        schedule.add_activity(Activity("B", "B", 5, ("A",)))
        errors = schedule.validate()
        assert errors == []


class TestCPM:
    """Test Critical Path Method calculations."""

    def test_simple_chain(self):
        """Test A -> B -> C chain."""
        schedule = Schedule()
        schedule.add_activity(Activity("A", "A", 5, ()))
        schedule.add_activity(Activity("B", "B", 3, ("A",)))
        schedule.add_activity(Activity("C", "C", 4, ("B",)))

        results = schedule.calculate_cpm()

        assert results["A"].earliest_start == 0
        assert results["A"].earliest_finish == 5
        assert results["A"].latest_start == 0
        assert results["A"].total_float == 0

        assert results["B"].earliest_start == 5
        assert results["B"].earliest_finish == 8
        assert results["B"].total_float == 0

        assert results["C"].earliest_start == 8
        assert results["C"].earliest_finish == 12
        assert results["C"].total_float == 0

    def test_parallel_paths(self):
        """Test parallel paths: A -> (B, C) -> D."""
        schedule = Schedule()
        schedule.add_activity(Activity("A", "A", 5, ()))
        schedule.add_activity(Activity("B", "B", 3, ("A",)))  # Longer path
        schedule.add_activity(Activity("C", "C", 1, ("A",)))  # Shorter path
        schedule.add_activity(Activity("D", "D", 2, ("B", "C")))

        results = schedule.calculate_cpm()

        # A is critical
        assert results["A"].total_float == 0

        # B is on critical path (longer)
        assert results["B"].earliest_start == 5
        assert results["B"].earliest_finish == 8
        assert results["B"].total_float == 0

        # C has float (shorter path)
        assert results["C"].earliest_start == 5
        assert results["C"].earliest_finish == 6
        assert results["C"].total_float == 2  # Can delay by 2 days

        # D waits for both
        assert results["D"].earliest_start == 8
        assert results["D"].earliest_finish == 10
        assert results["D"].total_float == 0

    def test_multiple_successors(self):
        """Test activity with multiple successors."""
        schedule = Schedule()
        schedule.add_activity(Activity("A", "A", 5, ()))
        schedule.add_activity(Activity("B", "B", 3, ("A",)))
        schedule.add_activity(Activity("C", "C", 2, ("A",)))
        schedule.add_activity(Activity("D", "D", 4, ("B",)))
        schedule.add_activity(Activity("E", "E", 1, ("C",)))

        results = schedule.calculate_cpm()

        # A is critical (both paths depend on it)
        assert results["A"].total_float == 0

        # B and D form critical path (longer)
        assert results["B"].total_float == 0
        assert results["D"].total_float == 0

        # C and E have float (project duration 12, C-E path = 5+2+1=8)
        # C: ES=5, EF=7, LF=11, LS=9, float=4
        # E: ES=7, EF=8, LF=12, LS=11, float=4
        assert results["C"].total_float == 4
        assert results["E"].total_float == 4

    def test_hand_computed_schedule_1(self):
        """
        Hand-computed test 1:
        A(5) -> B(3) -> D(2)
             -> C(1) -> D
        Project duration: 10
        """
        schedule = Schedule()
        schedule.add_activity(Activity("A", "A", 5, ()))
        schedule.add_activity(Activity("B", "B", 3, ("A",)))
        schedule.add_activity(Activity("C", "C", 1, ("A",)))
        schedule.add_activity(Activity("D", "D", 2, ("B", "C")))

        results = schedule.calculate_cpm()

        assert results["A"].earliest_start == 0
        assert results["A"].earliest_finish == 5
        assert results["A"].latest_start == 0
        assert results["A"].latest_finish == 5

        assert results["B"].earliest_start == 5
        assert results["B"].earliest_finish == 8
        assert results["B"].latest_start == 5
        assert results["B"].latest_finish == 8

        assert results["C"].earliest_start == 5
        assert results["C"].earliest_finish == 6
        assert results["C"].latest_start == 7  # Can start as late as 7
        assert results["C"].latest_finish == 8

        assert results["D"].earliest_start == 8
        assert results["D"].earliest_finish == 10

    def test_hand_computed_schedule_2(self):
        """
        Hand-computed test 2:
        A(3), B(5), C(2), D(4)
        A -> B -> C, A -> D, C -> D
        B has float: 5-3=2
        """
        schedule = Schedule()
        schedule.add_activity(Activity("A", "A", 3, ()))
        schedule.add_activity(Activity("B", "B", 5, ("A",)))
        schedule.add_activity(Activity("C", "C", 2, ("B",)))
        schedule.add_activity(Activity("D", "D", 4, ("A", "C")))

        results = schedule.calculate_cpm()

        assert results["A"].earliest_start == 0
        assert results["A"].earliest_finish == 3
        assert results["A"].total_float == 0

        assert results["B"].earliest_start == 3
        assert results["B"].earliest_finish == 8
        assert results["B"].total_float == 0  # Critical path

        assert results["C"].earliest_start == 8
        assert results["C"].earliest_finish == 10
        assert results["C"].total_float == 0

        assert results["D"].earliest_start == 10
        assert results["D"].earliest_finish == 14
        assert results["D"].total_float == 0

    def test_hand_computed_schedule_3(self):
        """
        Hand-computed test 3:
        Independent paths: A(5)->B(3), C(4)->D(2)
        Project duration = max(8, 6) = 8
        """
        schedule = Schedule()
        schedule.add_activity(Activity("A", "A", 5, ()))
        schedule.add_activity(Activity("B", "B", 3, ("A",)))
        schedule.add_activity(Activity("C", "C", 4, ()))
        schedule.add_activity(Activity("D", "D", 2, ("C",)))

        results = schedule.calculate_cpm()

        # A-B path (8 days total)
        assert results["A"].earliest_finish == 5
        assert results["B"].earliest_finish == 8
        assert results["A"].total_float == 0
        assert results["B"].total_float == 0

        # C-D path (6 days total)
        assert results["C"].earliest_finish == 4
        assert results["D"].earliest_finish == 6
        # C has 2 days float, D has 2 days float
        assert results["C"].total_float == 2
        assert results["D"].total_float == 2


class TestRiskClassification:
    """Test risk classification."""

    def test_high_risk(self):
        assert classify_risk(5, 3) == "high"  # slip > float
        assert classify_risk(1, 0) == "high"  # any slip on critical path

    def test_medium_risk(self):
        assert classify_risk(2, 5) == "medium"  # slip > 0 but within float
        assert classify_risk(1, 1) == "medium"

    def test_low_risk(self):
        assert classify_risk(0, 5) == "low"  # no slip
        assert classify_risk(0, 0) == "low"


class TestRiskRanking:
    """Test risk ranking."""

    def test_rank_items(self):
        items = [
            {"item_id": "I1", "item_type": "po", "vendor": "V1", "activity_id": "A1", "due_day": 10, "current_committed_day": 15},
            {"item_id": "I2", "item_type": "submittal", "vendor": "V2", "activity_id": "A2", "due_day": 10, "current_committed_day": 12},
            {"item_id": "I3", "item_type": "po", "vendor": "V3", "activity_id": "A3", "due_day": 10, "current_committed_day": None},
        ]

        # Create CPM results
        from engine.risk import CPMResult
        cpm_results = {
            "A1": CPMResult("A1", 0, 5, 0, 5, 0, True),   # float 0
            "A2": CPMResult("A2", 0, 5, 0, 5, 5, False),   # float 5
            "A3": CPMResult("A3", 0, 5, 0, 5, 3, False),   # float 3
        }

        risk_items = rank_items_by_risk(items, cpm_results, current_day=14)

        # I1: slip=5, float=0 -> high risk
        # I2: slip=2, float=5 -> medium risk
        # I3: slip=4 (14-10), float=3 -> high risk

        # Sort: high first, then by slip descending
        assert risk_items[0].item_id == "I1"  # high, slip 5
        assert risk_items[0].risk_classification == "high"
        assert risk_items[1].item_id == "I3"  # high, slip 4
        assert risk_items[1].risk_classification == "high"
        assert risk_items[2].item_id == "I2"  # medium
        assert risk_items[2].risk_classification == "medium"

    def test_top_10(self):
        items = [{"item_id": f"I{i}", "item_type": "po", "vendor": f"V{i}", "activity_id": f"A{i}",
                  "due_day": 10, "current_committed_day": 15} for i in range(15)]
        cpm_results = {
            f"A{i}": CPMResult(f"A{i}", 0, 5, 0, 5, 0, True) for i in range(15)
        }

        risk_items = rank_items_by_risk(items, cpm_results, current_day=14)
        top_10 = get_top_10_risk_items(risk_items)

        assert len(top_10) == 10

    def test_tie_breaking(self):
        """Test deterministic tie-breaking by item_id."""
        items = [
            {"item_id": "I2", "item_type": "po", "vendor": "V2", "activity_id": "A1", "due_day": 10, "current_committed_day": 15},
            {"item_id": "I1", "item_type": "po", "vendor": "V1", "activity_id": "A1", "due_day": 10, "current_committed_day": 15},
        ]
        cpm_results = {"A1": CPMResult("A1", 0, 5, 0, 5, 0, True)}

        risk_items = rank_items_by_risk(items, cpm_results, current_day=14)

        # Same risk, same slip -> sorted by item_id
        assert risk_items[0].item_id == "I1"
        assert risk_items[1].item_id == "I2"