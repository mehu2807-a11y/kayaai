"""Tests for Data Generation (M5)."""

import pytest
from data_gen.make_world import generate_world, write_world
from data_gen.vendors import (
    Vendor,
    VendorBehavior,
    VendorSimulator,
    create_all_vendors,
    create_vendor_scenarios,
)


class TestVendorCreation:
    """Test vendor generation."""

    def test_create_all_vendors(self):
        vendors = create_all_vendors(seed=42)
        assert len(vendors) == 20

        # Check all behaviors present
        behaviors = {v.behavior for v in vendors}
        assert VendorBehavior.REPLIES_LATE in behaviors
        assert VendorBehavior.VAGUE_REPLY in behaviors
        assert VendorBehavior.DOUBLE_REPLY in behaviors
        assert VendorBehavior.NEVER_REPLIES in behaviors
        assert VendorBehavior.CHANGES_DATE in behaviors

    def test_vendor_emails_unique(self):
        vendors = create_all_vendors(seed=42)
        emails = [v.email for v in vendors]
        assert len(emails) == len(set(emails))


class TestVendorBehaviors:
    """Test vendor simulator behaviors."""

    def test_never_replies(self):
        sim = VendorSimulator(seed=42)
        sim.add_vendor(Vendor("V1", "Ghost", "g@test.com", VendorBehavior.NEVER_REPLIES))
        sim.record_chase("V1", "I1", chase_day=5)
        replies = sim.generate_replies(current_day=10)
        assert len(replies) == 0

    def test_vague_reply(self):
        sim = VendorSimulator(seed=42)
        sim.add_vendor(Vendor("V1", "Vague", "v@test.com", VendorBehavior.VAGUE_REPLY))
        sim.record_chase("V1", "I1", chase_day=5)
        replies = sim.generate_replies(current_day=5)
        assert len(replies) == 1
        assert "targeting next week, subject to approval" in replies[0].reply_text

    def test_replies_late(self):
        sim = VendorSimulator(seed=42)
        sim.add_vendor(Vendor("V1", "Late", "l@test.com", VendorBehavior.REPLIES_LATE, reply_delay_days=5))
        sim.record_chase("V1", "I1", chase_day=5)

        # Before delay expires
        replies = sim.generate_replies(current_day=8)
        assert len(replies) == 0

        # After delay expires
        replies = sim.generate_replies(current_day=10)
        assert len(replies) == 1

    def test_changes_date(self):
        sim = VendorSimulator(seed=42)
        sim.add_vendor(Vendor("V1", "Changing", "c@test.com", VendorBehavior.CHANGES_DATE))
        sim.record_chase("V1", "I1", chase_day=5)
        replies1 = sim.generate_replies(current_day=5)
        assert "day 10" in replies1[0].reply_text

        # Reset and try second chase
        sim2 = VendorSimulator(seed=42)
        sim2.add_vendor(Vendor("V1", "Changing", "c@test.com", VendorBehavior.CHANGES_DATE))
        sim2.record_chase("V1", "I1", chase_day=5)
        sim2.record_chase("V1", "I1", chase_day=10)
        # Second reply would be day 15

    def test_double_reply(self):
        sim = VendorSimulator(seed=42)
        sim.add_vendor(Vendor("V1", "Double", "d@test.com", VendorBehavior.DOUBLE_REPLY))
        replies = sim.generate_double_reply("V1", "I1", current_day=5)
        assert len(replies) == 2
        assert replies[0].is_duplicate is False
        assert replies[1].is_duplicate is True

    def test_reproducible_replies(self):
        """Test replies are reproducible for same seed."""
        sim1 = VendorSimulator(seed=42)
        sim1.add_vendor(Vendor("V1", "Late", "l@test.com", VendorBehavior.REPLIES_LATE, reply_delay_days=3))
        sim1.record_chase("V1", "I1", chase_day=5)
        replies1 = sim1.generate_replies(current_day=8)

        sim2 = VendorSimulator(seed=42)
        sim2.add_vendor(Vendor("V1", "Late", "l@test.com", VendorBehavior.REPLIES_LATE, reply_delay_days=3))
        sim2.record_chase("V1", "I1", chase_day=5)
        replies2 = sim2.generate_replies(current_day=8)

        assert len(replies1) == len(replies2)
        assert replies1[0].reply_text == replies2[0].reply_text


class TestWorldGeneration:
    """Test synthetic world generation."""

    def test_generate_world(self):
        world = generate_world(seed=42)
        assert len(world["items"]) == 40
        assert len(world["activities"]) == 60
        assert len(world["vendors"]) == 20
        assert "ground_truth" in world

    def test_world_reproducible(self):
        world1 = generate_world(seed=42)
        world2 = generate_world(seed=42)

        assert len(world1["items"]) == len(world2["items"])
        for i in range(40):
            assert world1["items"][i]["item_id"] == world2["items"][i]["item_id"]
            assert world1["items"][i]["due_day"] == world2["items"][i]["due_day"]

    def test_world_different_seeds(self):
        world1 = generate_world(seed=42)
        world2 = generate_world(seed=123)

        # Should have same structure but different data
        assert len(world1["items"]) == len(world2["items"])
        # Due days should differ
        assert world1["items"][0]["due_day"] != world2["items"][0]["due_day"]

    def test_item_types(self):
        world = generate_world(seed=42)
        types = {item["item_type"] for item in world["items"]}
        assert types == {"submittal", "purchase_order"}

    def test_schedule_has_critical_path_and_float(self):
        from engine.risk import Activity, Schedule

        world = generate_world(seed=42)
        schedule = Schedule()
        for activity in world["activities"]:
            schedule.add_activity(Activity(
                activity_id=activity["activity_id"],
                name=activity["name"],
                duration_days=activity["duration_days"],
                predecessors=tuple(activity["predecessors"]),
            ))
        results = schedule.calculate_cpm()
        assert results["A18"].total_float == 0
        assert results["A31"].total_float > 0
        assert results["A46"].total_float > 0

    def test_activity_relationships(self):
        world = generate_world(seed=42)
        activities = {a["activity_id"]: a for a in world["activities"]}

        # Check predecessors are valid
        for act in world["activities"]:
            for pred in act.get("predecessors", []):
                assert pred in activities

    def test_ground_truth_separate(self):
        world = generate_world(seed=42)
        assert "ground_truth" in world
        assert "day" in world["ground_truth"]
        assert world["ground_truth"]["day"] == 14
        assert "top10_ids" in world["ground_truth"]

    def test_write_world(self, tmp_path):
        world = generate_world(seed=42)
        write_world(world, tmp_path)

        assert (tmp_path / "world.json").exists()
        assert (tmp_path / "ground_truth.json").exists()

        import json
        with open(tmp_path / "world.json") as f:
            public = json.load(f)
        assert "ground_truth" not in public


class TestVendorScenarios:
    """Test vendor scenario creation."""

    def test_create_scenarios(self):
        scenarios = create_vendor_scenarios(seed=42)
        assert len(scenarios) == 5
        assert "replies_late" in scenarios
        assert "vague_reply" in scenarios
        assert "double_reply" in scenarios
        assert "never_replies" in scenarios
        assert "changes_date" in scenarios

    def test_scenario_vendors(self):
        scenarios = create_vendor_scenarios(seed=42)
        for name, sim in scenarios.items():
            assert len(sim.vendors) > 0