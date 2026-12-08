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
from dataclasses import dataclass
from enum import Enum
from typing import Optional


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
    reply_delay_days: int = 0


@dataclass
class VendorReply:
    """A vendor reply to a chase."""

    vendor_id: str
    item_id: str
    reply_text: str
    reply_day: int
    is_duplicate: bool = False


class VendorSimulator:
    """Simulates vendor replies deterministically without duplicate generation."""

    def __init__(self, seed: int = 42):
        self.seed = seed
        self.rng = random.Random(seed)
        self.vendors: dict[str, Vendor] = {}
        self.replies: list[VendorReply] = []
        self._chase_history: dict[str, list[int]] = {}
        # Tracks specific chase indices (vendor_id, item_id, chase_idx) already replied to
        self._replied_chases: set[tuple[str, str, int]] = set()

    def add_vendor(self, vendor: Vendor) -> None:
        self.vendors[vendor.vendor_id] = vendor

    def record_chase(self, vendor_id: str, item_id: str, chase_day: int) -> None:
        key = f"{vendor_id}|{item_id}"
        if key not in self._chase_history:
            self._chase_history[key] = []
        self._chase_history[key].append(chase_day)

    def mark_chase_replied(self, vendor_id: str, item_id: str, chase_idx: int) -> None:
        """Mark an existing chase index as already replied (used during restart recovery)."""
        self._replied_chases.add((vendor_id, item_id, chase_idx))

    def generate_replies(self, current_day: int) -> list[VendorReply]:
        """Generate due replies once per chase index (never duplicating delayed replies)."""
        new_replies: list[VendorReply] = []

        for key, chase_days in self._chase_history.items():
            vendor_id, item_id = key.split("|", 1)
            vendor = self.vendors.get(vendor_id)
            if not vendor:
                continue

            for chase_idx, chase_day in enumerate(chase_days):
                if (vendor_id, item_id, chase_idx) in self._replied_chases:
                    continue

                chase_count = chase_idx + 1
                reply = self._generate_reply(vendor, item_id, chase_count, chase_day, current_day)
                if reply is not None:
                    self._replied_chases.add((vendor_id, item_id, chase_idx))
                    self.replies.append(reply)
                    new_replies.append(reply)

        return new_replies

    def _generate_reply(
        self,
        vendor: Vendor,
        item_id: str,
        chase_count: int,
        chase_day: int,
        current_day: int,
    ) -> Optional[VendorReply]:
        behavior = vendor.behavior

        if behavior == VendorBehavior.NEVER_REPLIES:
            return None

        reply_day = (
            chase_day + vendor.reply_delay_days
            if behavior == VendorBehavior.REPLIES_LATE
            else chase_day
        )

        if reply_day > current_day:
            return None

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
                pushed_day = max(15, chase_day + 5)
                reply_text = f"We need to push delivery to day {pushed_day}."
        elif behavior == VendorBehavior.REPLIES_LATE:
            target_day = 10 if chase_day <= 10 else chase_day + 4
            reply_text = f"We will deliver by day {target_day}."
        else:
            reply_text = "We will deliver by day 10."

        return VendorReply(
            vendor_id=vendor.vendor_id,
            item_id=item_id,
            reply_text=reply_text,
            reply_day=reply_day,
        )

    def generate_double_reply(
        self, vendor_id: str, item_id: str, current_day: int
    ) -> list[VendorReply]:
        """Generate a double reply (two replies for one chase)."""
        vendor = self.vendors.get(vendor_id)
        if not vendor or vendor.behavior != VendorBehavior.DOUBLE_REPLY:
            return []

        reply1 = VendorReply(
            vendor_id=vendor_id,
            item_id=item_id,
            reply_text="We will deliver by day 10.",
            reply_day=current_day,
        )
        reply2 = VendorReply(
            vendor_id=vendor_id,
            item_id=item_id,
            reply_text="targeting next week, subject to approval",
            reply_day=current_day,
            is_duplicate=True,
        )
        self.replies.extend([reply1, reply2])
        return [reply1, reply2]

    def get_replies_for_item(self, item_id: str) -> list[VendorReply]:
        return [r for r in self.replies if r.item_id == item_id]

    def reset(self) -> None:
        self.replies.clear()
        self._chase_history.clear()
        self._replied_chases.clear()


def create_vendor_scenarios(seed: int = 42) -> dict[str, VendorSimulator]:
    scenarios = {}

    sim1 = VendorSimulator(seed)
    sim1.add_vendor(Vendor("V001", "Late Supplier", "late@supplier.com", VendorBehavior.REPLIES_LATE, reply_delay_days=5))
    scenarios["replies_late"] = sim1

    sim2 = VendorSimulator(seed)
    sim2.add_vendor(Vendor("V002", "Vague Vendor", "vague@vendor.com", VendorBehavior.VAGUE_REPLY))
    scenarios["vague_reply"] = sim2

    sim3 = VendorSimulator(seed)
    sim3.add_vendor(Vendor("V003", "Double Reply Co", "double@co.com", VendorBehavior.DOUBLE_REPLY))
    scenarios["double_reply"] = sim3

    sim4 = VendorSimulator(seed)
    sim4.add_vendor(Vendor("V004", "Ghost Vendor", "ghost@vendor.com", VendorBehavior.NEVER_REPLIES))
    scenarios["never_replies"] = sim4

    sim5 = VendorSimulator(seed)
    sim5.add_vendor(Vendor("V005", "Changing Dates Inc", "changing@dates.com", VendorBehavior.CHANGES_DATE))
    scenarios["changes_date"] = sim5

    return scenarios


def create_all_vendors(seed: int = 42) -> list[Vendor]:
    """Create 20 fictional vendors on .example domain."""
    rng = random.Random(seed)
    behaviors = [
        VendorBehavior.REPLIES_LATE,
        VendorBehavior.VAGUE_REPLY,
        VendorBehavior.DOUBLE_REPLY,
        VendorBehavior.NEVER_REPLIES,
        VendorBehavior.CHANGES_DATE,
    ]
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
    for i in range(1, 21):
        behavior = behaviors[i % len(behaviors)]
        slug = names[i - 1].lower().replace(" ", "-")
        vendors.append(
            Vendor(
                vendor_id=f"V{i:03d}",
                name=names[i - 1],
                email=f"bids@{slug}.example",
                behavior=behavior,
                reply_delay_days=rng.randint(2, 7) if behavior == VendorBehavior.REPLIES_LATE else 0,
            )
        )
    return vendors
