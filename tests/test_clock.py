"""Tests for Simulated Clock (M2)."""

import pytest
from engine.clock import SimulatedClock, ClockState


class TestClockState:
    """Test ClockState value object."""

    def test_ts_sim(self):
        state = ClockState(current_day=5, current_hour=12)
        assert state.ts_sim == 5 * 24 + 12

    def test_advance_days(self):
        state = ClockState(current_day=5, current_hour=0)
        new_state = state.advance_days(3)
        assert new_state.current_day == 8
        assert new_state.current_hour == 0

    def test_advance_hours(self):
        state = ClockState(current_day=5, current_hour=0)
        new_state = state.advance_hours(36)
        assert new_state.current_day == 6
        assert new_state.current_hour == 12

    def test_advance_hours_with_existing_hours(self):
        state = ClockState(current_day=5, current_hour=10)
        new_state = state.advance_hours(20)
        assert new_state.current_day == 6
        assert new_state.current_hour == 6


class TestSimulatedClock:
    """Test event-backed simulated clock."""

    def test_initial_state(self, clock):
        state = clock.rebuild()
        assert state.current_day == 0
        assert state.current_hour == 0

    def test_set_time(self, clock):
        clock.set_time(day=5, hour=10)
        state = clock.rebuild()
        assert state.current_day == 5
        assert state.current_hour == 10

    def test_advance_days(self, clock):
        clock.set_time(0, 0)
        clock.advance(days=3)
        assert clock.current_day == 3

    def test_advance_hours(self, clock):
        clock.set_time(0, 0)
        clock.advance(hours=36)
        state = clock.current_state
        assert state.current_day == 1
        assert state.current_hour == 12

    def test_rebuild_from_events(self, clock, event_store, job_id):
        """Test clock rebuilds correctly from events."""
        clock.set_time(0, 0)
        clock.advance(days=3)
        clock.advance(hours=12)

        # New clock instance rebuilds from same events
        clock2 = SimulatedClock(event_store, job_id)
        state = clock2.rebuild()
        assert state.current_day == 3
        assert state.current_hour == 12

    def test_deterministic_replay(self, clock, event_store, job_id):
        """Test replaying same events produces identical time state."""
        clock.set_time(0, 0)
        clock.advance(days=1)
        clock.advance(days=2)
        clock.advance(hours=6)

        clock2 = SimulatedClock(event_store, job_id)
        clock2.rebuild()
        clock3 = SimulatedClock(event_store, job_id)
        clock3.rebuild()

        assert clock2.ts_sim == clock3.ts_sim
        assert clock2.current_day == clock3.current_day