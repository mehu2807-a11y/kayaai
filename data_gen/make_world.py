"""Reproducible synthetic world generation (40 items, 60 activities)."""

from __future__ import annotations

import argparse
import json
import random
from pathlib import Path
from typing import Any

from data_gen.vendors import VendorBehavior, create_all_vendors
from engine.risk import Activity, Schedule


def generate_world(seed: int = 42) -> dict[str, Any]:
    """Generate a deterministic world. Ground truth is kept in a separate key."""
    rng = random.Random(seed)
    vendors = create_all_vendors(seed)
    schedule = Schedule()

    # Keep the same random draws as before so item due dates do not move.
    for _ in range(60):
        rng.randint(1, 5)

    # One long path is critical. Two short paths run beside it and carry float.
    for i in range(1, 61):
        if i <= 30:
            predecessors = () if i == 1 else (f"A{i - 1:02d}",)
            duration = 4
        elif i <= 45:
            predecessors = () if i == 31 else (f"A{i - 1:02d}",)
            duration = 1
        else:
            predecessors = () if i == 46 else (f"A{i - 1:02d}",)
            duration = 1
        schedule.add_activity(Activity(
            activity_id=f"A{i:02d}",
            name=f"Activity {i:02d}",
            duration_days=duration,
            predecessors=predecessors,
        ))
    cpm = schedule.calculate_cpm()

    items: list[dict[str, Any]] = []
    ground_truth: dict[str, Any] = {"day": 14, "items": {}}
    for i in range(1, 41):
        vendor = vendors[(i - 1) % len(vendors)]
        item_type = "submittal" if i % 2 else "purchase_order"
        due_day = rng.randint(-12, 8)
        activity_id = f"A{((i - 1) % 60) + 1:02d}"
        item_id = f"I{i:03d}"
        # These are future facts used by the simulator, never decisions for the engine.
        confirmed_day = due_day + rng.randint(3, 16)
        items.append({
            "item_id": item_id,
            "item_type": item_type,
            "vendor_id": vendor.vendor_id,
            "vendor": vendor.name,
            "vendor_email": vendor.email,
            "activity_id": activity_id,
            "due_day": due_day,
            "description": f"Synthetic {item_type.replace('_', ' ')} {i:02d}",
        })
        ground_truth["items"][item_id] = {
            "expected_slip_day14": max(0, confirmed_day - due_day),
            "float": cpm[activity_id].total_float,
            "high_risk": confirmed_day - due_day > cpm[activity_id].total_float,
        }

    truth_ids = sorted(
        ground_truth["items"],
        key=lambda item_id: (
            0 if ground_truth["items"][item_id]["high_risk"] else 1,
            -ground_truth["items"][item_id]["expected_slip_day14"],
            item_id,
        ),
    )
    ground_truth["top10_ids"] = truth_ids[:10]

    return {
        "schema_version": "1.0",
        "seed": seed,
        "items": items,
        "activities": [
            {
                "activity_id": a.activity_id,
                "name": a.name,
                "duration_days": a.duration_days,
                "predecessors": list(a.predecessors),
            }
            for a in schedule.activities.values()
        ],
        "vendors": [
            {
                "vendor_id": v.vendor_id,
                "name": v.name,
                "email": v.email,
                "behavior": v.behavior.value,
                "reply_delay_days": v.reply_delay_days,
            }
            for v in vendors
        ],
        "ground_truth": ground_truth,
    }


def write_world(world: dict[str, Any], output_dir: str | Path) -> None:
    """Write public inputs and ground truth to separate files."""
    output = Path(output_dir)
    output.mkdir(parents=True, exist_ok=True)
    public = {k: v for k, v in world.items() if k != "ground_truth"}
    (output / "world.json").write_text(
        json.dumps(public, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    (output / "schedule.json").write_text(
        json.dumps(public["activities"], indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    (output / "ground_truth.json").write_text(
        json.dumps(world["ground_truth"], indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )


def load_public_project(project_dir: str | Path, root: str | Path) -> dict[str, Any] | None:
    """Read a project directory. ground_truth.json is never opened."""
    directory = Path(project_dir)
    if not directory.is_absolute():
        directory = Path(root) / directory
    world_file = directory / "world.json"
    if not world_file.is_file():
        return None
    data = json.loads(world_file.read_text(encoding="utf-8"))
    data.pop("ground_truth", None)
    if not data.get("items") or not data.get("activities") or not data.get("vendors"):
        return None
    relative = Path(project_dir).as_posix().strip("/")
    data["_project_dir"] = relative
    return data


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--output", default="data/world")
    args = parser.parse_args()
    world = generate_world(args.seed)
    write_world(world, args.output)
    print(f"Generated {len(world['items'])} items and {len(world['activities'])} activities at {args.output}")


if __name__ == "__main__":
    main()
