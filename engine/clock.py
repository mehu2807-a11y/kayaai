"""
Deterministic simulated clock for the Unattended Week engine.

Time is advanced only through events - never using system clock.
All policy decisions use the simulated clock.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

from engine.events import Event, EventStore


@dataclass(frozen=True)
class ClockState:
    """Current state of the simulated clock."""
    current_day: int
    current_hour: int = 0

    @property
    def ts_sim(self) -> int:
        """Get simulated timestamp as days * 24 + hours."""
        return self.current_day * 24 + self.current_hour

    def advance_days(self, days: int) -> ClockState:
        """Advance the clock by a number of days."""
        return ClockState(current_day=self.current_day + days, current_hour=self.current_hour)

    def advance_hours(self, hours: int) -> ClockState:
        """Advance the clock by hours."""
        total_hours = self.current_day * 24 + self.current_hour + hours
        return ClockState(current_day=total_hours // 24, current_hour=total_hours % 24)


class SimulatedClock:
    """
    Deterministic simulated clock backed by event store.

    Clock state is reconstructed by replaying clock advancement events.
    """

    def __init__(self, event_store: EventStore, job_id: str):
        self.event_store = event_store
        self.job_id = job_id
        self._state: Optional[ClockState] = None

    def rebuild(self) -> ClockState:
        """Rebuild clock state by replaying clock events."""
        events = self.event_store.get_all_events(self.job_id)
        state = ClockState(current_day=0, current_hour=0)

        for event in events:
            if event.type == "clock_advanced":
                import json
                payload = json.loads(event.payload_json)
                days = payload.get("days", 0)
                hours = payload.get("hours", 0)
                state = state.advance_days(days).advance_hours(hours)
            elif event.type == "clock_set":
                import json
                payload = json.loads(event.payload_json)
                state = ClockState(
                    current_day=payload.get("day", 0),
                    current_hour=payload.get("hour", 0)
                )

        self._state = state
        return state

    @property
    def current_state(self) -> ClockState:
        """Get current clock state (rebuilds if needed)."""
        if self._state is None:
            return self.rebuild()
        return self._state

    @property
    def current_day(self) -> int:
        """Get current simulated day."""
        return self.current_state.current_day

    @property
    def ts_sim(self) -> int:
        """Get current simulated timestamp."""
        return self.current_state.ts_sim

    def advance(self, days: int = 0, hours: int = 0) -> ClockState:
        """Advance the clock and record the event."""
        state = self.current_state
        new_state = state.advance_days(days).advance_hours(hours)

        # Record clock advancement event
        import json
        payload = {"days": days, "hours": hours}
        event = Event(
            seq=0,  # Will be assigned by event store
            ts_sim=new_state.ts_sim,
            job_id=self.job_id,
            type="clock_advanced",
            payload_json=json.dumps(payload, sort_keys=True),
            idem_key=None
        )
        self.event_store.append(event)

        self._state = new_state
        return new_state

    def advance_daily_ticks(self, days: int) -> ClockState:
        """Advance the clock by ``days`` separate daily events in one batch transaction."""
        if days <= 0:
            return self.current_state
        if days == 1:
            return self.advance(days=1)

        import json

        payload_json = json.dumps({"days": 1, "hours": 0}, sort_keys=True)
        events: list[Event] = []
        state = self.current_state
        for _ in range(days):
            state = state.advance_days(1)
            events.append(
                Event(
                    seq=0,
                    ts_sim=state.ts_sim,
                    job_id=self.job_id,
                    type="clock_advanced",
                    payload_json=payload_json,
                    idem_key=None,
                )
            )
        self.event_store.append_batch(events)
        self._state = state
        return state

    def set_time(self, day: int, hour: int = 0) -> ClockState:
        """Set the clock to a specific time (for initialization)."""
        new_state = ClockState(current_day=day, current_hour=hour)

        import json
        payload = {"day": day, "hour": hour}
        event = Event(
            seq=0,
            ts_sim=new_state.ts_sim,
            job_id=self.job_id,
            type="clock_set",
            payload_json=json.dumps(payload, sort_keys=True),
            idem_key=None
        )
        self.event_store.append(event)

        self._state = new_state
        return new_state