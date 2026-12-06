"""
Vendor simulator with scripted behaviors.

Supports five vendor behaviors:
1. replies_late - Replies after a delay
2. vague_reply - Gives vague/unclear response (includes "targeting next week, subject to approval")
3. double_reply - Sends two replies
4. never_replies - Never responds
5. changes_date - Changes a previously confirmed date
"""

from __future__ import annotations

import random
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Optional


class VendorBehavior(str, Enum):
    """Scripted vendor behaviors."""
    REPLIES_LATE = "replies_late"
    VAGUE_REPLY = "vague_reply"
    DOUBLE_REPLY = "double_reply"
    NEVER_REPLIES = "never_replies"
    CHANGES_DATE = "changes_date"


@dataclass(frozen=True)
class Vendor:
    """A vendor record."""
    vendor_id: str
    name: str
    email: str
    behavior: VendorBehavior
    reply_delay_days: int = 0  # For replies_late behavior


@dataclass
class VendorReply:
    """A vendor reply to a chase."""
    vendor_id: str
    item_id: str
    reply_text: str
    reply_day: int  # Simulated day when reply arrives
    is_duplicate: bool = False


class VendorSimulator:
    """
    Simulates vendor replies based on scripted behaviors.

    Reproducible for a given seed and scenario.
    """

    def __init__(self, seed: int = 42):
        self.seed = seed
        self.rng = random.Random(seed)
        self.vendors: dict[str, Vendor] = {}
        self.replies: list[VendorReply] = []
        self._chase_history: dict[str, list[int]] = {}  # (vendor_id, item_id) -> list of chase_days

    def add_vendor(self, vendor: Vendor) -> None:
        """Add a vendor to the simulator."""
        self.vendors[vendor.vendor_id] = vendor

    def record_chase(self, vendor_id: str, item_id: str, chase_day: int) -> None:
        """Record that a chase was sent."""
        key = f"{vendor_id}|{item_id}"
        if key not in self._chase_history:
            self._chase_history[key] = []
        self._chase_history[key].append(chase_day)

    def generate_replies(self, current_day: int) -> list[VendorReply]:
        """
        Generate replies that are due on or before the current day.

        Returns list of new replies generated at this day.
        """
        new_replies = []

        for key, chase_days in self._chase_history.items():
            vendor_id, item_id = key.split("|", 1)
            vendor = self.vendors.get(vendor_id)
            if not vendor:
                continue

            # For each chase day that hasn't been replied to yet
            for chase_idx, chase_day in enumerate(chase_days):
                chase_count = chase_idx + 1

                # Check if vendor has already replied to this specific chase
                already_replied = any(
                    r.vendor_id == vendor_id and r.item_id == item_id and r.reply_day == chase_day and not r.is_duplicate
                    for r in self.replies
                )
                if already_replied:
                    continue

                # Generate reply based on behavior
                reply = self._generate_reply(vendor, item_id, chase_count, chase_day, current_day)
                if reply:
                    self.replies.append(reply)
                    new_replies.append(reply)

        return new_replies

    def _generate_reply(
        self,
        vendor: Vendor,
        item_id: str,
        chase_count: int,
        chase_day: int,
        current_day: int
    ) -> Optional[VendorReply]:
        """Generate a single reply based on vendor behavior."""
        behavior = vendor.behavior

        if behavior == VendorBehavior.NEVER_REPLIES:
            return None

        # Calculate reply day
        if behavior == VendorBehavior.REPLIES_LATE:
            reply_day = chase_day + vendor.reply_delay_days
        else:
            reply_day = chase_day

        # Only generate if reply day <= current day
        if reply_day > current_day:
            return None

        # Generate reply text based on behavior
        if behavior == VendorBehavior.VAGUE_REPLY:
            reply_text = "targeting next week, subject to approval"

        elif behavior == VendorBehavior.DOUBLE_REPLY:
            if chase_count == 1:
                reply_text = "We will deliver by day 10."
            else:
                reply_text = "targeting next week, subject to approval"

        elif behavior == VendorBehavior.CHANGES_DATE:
            if chase_count == 1:
                reply_text = "We will deliver by day 10."
            else:
                reply_text = "We need to push delivery to day 15."

        elif behavior == VendorBehavior.REPLIES_LATE:
            # Reply comes after the delay
            reply_text = "We will deliver by day 10."

        else:
            reply_text = "We will deliver by day 10."

        return VendorReply(
            vendor_id=vendor.vendor_id,
            item_id=item_id,
            reply_text=reply_text,
            reply_day=reply_day
        )

    def generate_double_reply(self, vendor_id: str, item_id: str, current_day: int) -> list[VendorReply]:
        """Generate a double reply (two replies for one chase)."""
        vendor = self.vendors.get(vendor_id)
        if not vendor or vendor.behavior != VendorBehavior.DOUBLE_REPLY:
            return []

        # First reply
        reply1 = VendorReply(
            vendor_id=vendor_id,
            item_id=item_id,
            reply_text="We will deliver by day 10.",
            reply_day=current_day
        )

        # Second reply (duplicate/vague)
        reply2 = VendorReply(
            vendor_id=vendor_id,
            item_id=item_id,
            reply_text="targeting next week, subject to approval",
            reply_day=current_day,
            is_duplicate=True
        )

        self.replies.extend([reply1, reply2])
        return [reply1, reply2]

    def get_replies_for_item(self, item_id: str) -> list[VendorReply]:
        """Get all replies for an item."""
        return [r for r in self.replies if r.item_id == item_id]

    def reset(self) -> None:
        """Reset simulator state."""
        self.replies.clear()
        self._chase_history.clear()


def create_vendor_scenarios(seed: int = 42) -> dict[str, VendorSimulator]:
    """
    Create vendor simulators for all scenarios.

    Returns a dict mapping scenario names to configured simulators.
    """
    scenarios = {}

    # Scenario 1: Replies late
    sim1 = VendorSimulator(seed)
    sim1.add_vendor(Vendor("V001", "Late Supplier", "late@supplier.com", VendorBehavior.REPLIES_LATE, reply_delay_days=5))
    scenarios["replies_late"] = sim1

    # Scenario 2: Vague reply
    sim2 = VendorSimulator(seed)
    sim2.add_vendor(Vendor("V002", "Vague Vendor", "vague@vendor.com", VendorBehavior.VAGUE_REPLY))
    scenarios["vague_reply"] = sim2

    # Scenario 3: Double reply
    sim3 = VendorSimulator(seed)
    sim3.add_vendor(Vendor("V003", "Double Reply Co", "double@co.com", VendorBehavior.DOUBLE_REPLY))
    scenarios["double_reply"] = sim3

    # Scenario 4: Never replies
    sim4 = VendorSimulator(seed)
    sim4.add_vendor(Vendor("V004", "Ghost Vendor", "ghost@vendor.com", VendorBehavior.NEVER_REPLIES))
    scenarios["never_replies"] = sim4

    # Scenario 5: Changes date
    sim5 = VendorSimulator(seed)
    sim5.add_vendor(Vendor("V005", "Changing Dates Inc", "changing@dates.com", VendorBehavior.CHANGES_DATE))
    scenarios["changes_date"] = sim5

    return scenarios


def create_all_vendors(seed: int = 42) -> list[Vendor]:
    """Create all vendors for the synthetic world (40 items need vendors)."""
    rng = random.Random(seed)

    behaviors = [
        VendorBehavior.REPLIES_LATE,
        VendorBehavior.VAGUE_REPLY,
        VendorBehavior.DOUBLE_REPLY,
        VendorBehavior.NEVER_REPLIES,
        VendorBehavior.CHANGES_DATE,
    ]

    # Fictional companies. The domain is example.com so none of these are real suppliers.
    names = [
        "Northline Electric",
        "Harbor Switchgear",
        "Kestrel Controls",
        "Redwood Mechanical",
        "Sable Busway",
        "Meridian Panels",
        "Oak and Cable",
        "Westpier Transformers",
        "Lumen Distribution",
        "Copperline Gear",
        "Fieldstone HVAC",
        "Brightspan Lighting",
        "Ironwharf Steel",
        "Palisade Fire Protection",
        "Driftwood Doors",
        "Highwater Pumps",
        "Quarry Concrete",
        "Nimbus Cooling",
        "Trailhead Safety",
        "Eastbank Cabling",
    ]
    vendors = []
    for i in range(1, 21):  # 20 vendors for 40 items
        behavior = behaviors[i % len(behaviors)]
        slug = names[i - 1].lower().replace(" ", "-")
        vendor = Vendor(
            vendor_id=f"V{i:03d}",
            name=names[i - 1],
            email=f"bids@{slug}.example",
            behavior=behavior,
            reply_delay_days=rng.randint(2, 7) if behavior == VendorBehavior.REPLIES_LATE else 0
        )
        vendors.append(vendor)

    return vendors