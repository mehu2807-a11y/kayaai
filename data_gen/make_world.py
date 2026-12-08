"""Reproducible synthetic world generation, realistic construction projects, and safe project validation."""

from __future__ import annotations

import argparse
import json
import random
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field, ValidationError

from data_gen.vendors import create_all_vendors
from engine.risk import Activity, Schedule


class ProjectItemSchema(BaseModel):
    item_id: str = Field(min_length=1)
    item_type: str = Field(min_length=1)
    vendor_id: str = Field(min_length=1)
    vendor: str = Field(min_length=1)
    vendor_email: str = Field(min_length=1)
    activity_id: str = Field(min_length=1)
    due_day: int


class ProjectActivitySchema(BaseModel):
    activity_id: str = Field(min_length=1)
    name: str = Field(min_length=1)
    duration_days: int = Field(ge=0)
    predecessors: list[str] = Field(default_factory=list)


class ProjectVendorSchema(BaseModel):
    vendor_id: str = Field(min_length=1)
    name: str = Field(min_length=1)
    email: str = Field(min_length=1)
    behavior: str = Field(min_length=1)
    reply_delay_days: int = Field(default=0, ge=0)


class PublicProjectSchema(BaseModel):
    items: list[ProjectItemSchema] = Field(min_length=1)
    activities: list[ProjectActivitySchema] = Field(min_length=1)
    vendors: list[ProjectVendorSchema] = Field(min_length=1)


def generate_world(seed: int = 42) -> dict[str, Any]:
    """Generate deterministic benchmark world (40 items, 60 activities). Ground truth is kept separate."""
    rng = random.Random(seed)
    vendors = create_all_vendors(seed)
    schedule = Schedule()

    for _ in range(60):
        rng.randint(1, 5)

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
        schedule.add_activity(
            Activity(
                activity_id=f"A{i:02d}",
                name=f"Activity {i:02d}",
                duration_days=duration,
                predecessors=predecessors,
            )
        )
    cpm = schedule.calculate_cpm()

    items: list[dict[str, Any]] = []
    ground_truth: dict[str, Any] = {"day": 14, "items": {}}
    for i in range(1, 41):
        vendor = vendors[(i - 1) % len(vendors)]
        item_type = "submittal" if i % 2 else "purchase_order"
        due_day = rng.randint(-12, 8)
        activity_id = f"A{((i - 1) % 60) + 1:02d}"
        item_id = f"I{i:03d}"
        confirmed_day = due_day + rng.randint(3, 16)
        items.append(
            {
                "item_id": item_id,
                "item_type": item_type,
                "vendor_id": vendor.vendor_id,
                "vendor": vendor.name,
                "vendor_email": vendor.email,
                "activity_id": activity_id,
                "due_day": due_day,
                "description": f"Synthetic {item_type.replace('_', ' ')} {i:02d}",
            }
        )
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


def generate_realistic_project(seed: int = 101) -> dict[str, Any]:
    """Generate a realistic converging commercial tower construction project (trades, milestones, submittals & POs)."""
    rng = random.Random(seed)
    vendors = create_all_vendors(seed)

    raw_activities = [
        ("M01", "Site Mobilization & Permit Release", 5, []),
        ("S01", "Foundation & Anchor Bolt Submittal Review", 6, ["M01"]),
        ("S02", "Foundation Concrete Pour & Cure", 14, ["S01"]),
        ("S03", "Structural Steel Shop Drawings Approval", 10, ["M01"]),
        ("S04", "Structural Steel Fabrication & Delivery", 24, ["S03"]),
        ("S05", "Primary Steel Erection (Levels 1-10)", 22, ["S02", "S04"]),
        ("E01", "Main Switchgear Submittal & Coordination", 12, ["M01"]),
        ("E02", "Main Switchgear Factory Fabrication", 32, ["E01"]),
        ("E03", "Electrical Room Rough-In & Conduit", 14, ["S05"]),
        ("E04", "Switchgear Setting & Main Tie-In", 10, ["E02", "E03"]),
        ("H01", "Chiller & AHU Equipment Submittals", 9, ["M01"]),
        ("H02", "Chiller Plant Delivery & Rigging", 20, ["H01", "S05"]),
        ("H03", "HVAC Piping & Ductwork Risers", 16, ["H02"]),
        ("F01", "Fire Pump & Sprinkler Hydraulic Submittals", 7, ["M01"]),
        ("F02", "Fire Protection Mains & Riser Install", 12, ["F01", "S05"]),
        ("A01", "Curtain Wall Mockup & Glazing Submittals", 10, ["S03"]),
        ("A02", "Exterior Curtain Wall Panel Installation", 18, ["A01", "S05"]),
        ("C01", "BMS Controls & Fire Alarm Integration", 10, ["E04", "H03", "F02"]),
        ("C02", "Integrated Systems Commissioning & Handover", 12, ["C01", "A02"]),
    ]

    schedule = Schedule()
    for act_id, name, dur, preds in raw_activities:
        schedule.add_activity(Activity(act_id, name, dur, tuple(preds)))
    cpm = schedule.calculate_cpm()

    packages = [
        ("Main 4000A Switchgear Submittal", "submittal", "E01"),
        ("Main 4000A Switchgear Purchase Order", "purchase_order", "E02"),
        ("Anchor Bolt & Embed Submittal", "submittal", "S01"),
        ("Structural Steel Wide-Flange Mill Order", "purchase_order", "S04"),
        ("400-Ton Centrifugal Chiller Submittal", "submittal", "H01"),
        ("Chiller & AHU Equipment Purchase Order", "purchase_order", "H02"),
        ("Fire Pump & Jockey Pump Submittal", "submittal", "F01"),
        ("Fire Sprinkler Riser Pipe Package PO", "purchase_order", "F02"),
        ("Curtain Wall Glazing & Mullion Submittal", "submittal", "A01"),
        ("Unitized Curtain Wall Panels PO", "purchase_order", "A02"),
        ("BMS DDC Controller & Sensor Submittal", "submittal", "C01"),
        ("High-Voltage Feeder Cable PO", "purchase_order", "E03"),
        ("Emergency Generator Transfer Switch Submittal", "submittal", "E04"),
        ("Roofing Membrane & Insulation PO", "purchase_order", "S05"),
        ("RFI-014 Switchgear Pad Housekeeping Curb", "rfi", "E04"),
    ]

    items: list[dict[str, Any]] = []
    ground_truth: dict[str, Any] = {"day": 14, "items": {}}
    for idx, (desc, item_type, act_id) in enumerate(packages, start=1):
        vendor = vendors[(idx - 1) % len(vendors)]
        item_id = f"CT-{idx:03d}"
        due_day = rng.randint(-6, 9)
        confirmed_day = due_day + rng.randint(4, 18)
        items.append(
            {
                "item_id": item_id,
                "item_type": item_type,
                "vendor_id": vendor.vendor_id,
                "vendor": vendor.name,
                "vendor_email": vendor.email,
                "activity_id": act_id,
                "due_day": due_day,
                "description": desc,
            }
        )
        ground_truth["items"][item_id] = {
            "expected_slip_day14": max(0, confirmed_day - due_day),
            "float": cpm[act_id].total_float,
            "high_risk": confirmed_day - due_day > cpm[act_id].total_float,
        }

    return {
        "schema_version": "1.0",
        "seed": seed,
        "project_name": "Commercial Tower Core & Shell",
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


def validate_project_data(data: dict[str, Any]) -> list[str]:
    """Validate project schema and schedule DAG before creating a job."""
    errors: list[str] = []
    try:
        PublicProjectSchema.model_validate(data)
    except ValidationError as exc:
        return [f"Schema validation error: {exc.errors()[0]['msg']}"]

    schedule = Schedule()
    for act in data.get("activities", []):
        schedule.add_activity(
            Activity(
                activity_id=act["activity_id"],
                name=act["name"],
                duration_days=act["duration_days"],
                predecessors=tuple(act.get("predecessors", [])),
            )
        )
    errors.extend(schedule.validate())
    return errors


def load_public_project(project_dir: str | Path, root: str | Path) -> dict[str, Any] | None:
    """Read public project directory (world.json + independent schedule.json if present). Never reads ground_truth.json."""
    root_path = Path(root).resolve()
    raw_path = Path(project_dir)
    if raw_path.is_absolute():
        directory = raw_path.resolve()
    else:
        directory = (root_path / raw_path).resolve()
        try:
            directory.relative_to(root_path)
        except ValueError:
            return None

    world_file = directory / "world.json"
    if not world_file.is_file():
        return None
    try:
        data = json.loads(world_file.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return None
    if not isinstance(data, dict):
        return None
    data.pop("ground_truth", None)

    schedule_file = directory / "schedule.json"
    if schedule_file.is_file() and not data.get("activities"):
        try:
            activities = json.loads(schedule_file.read_text(encoding="utf-8"))
            if isinstance(activities, list):
                data["activities"] = activities
        except (json.JSONDecodeError, OSError):
            pass

    if not data.get("items") or not data.get("activities") or not data.get("vendors"):
        return None
    relative = Path(project_dir).as_posix().strip("/")
    data["_project_dir"] = relative
    return data


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--output", default="data/world")
    parser.add_argument("--realistic", action="store_true")
    args = parser.parse_args()
    world = generate_realistic_project(args.seed) if args.realistic else generate_world(args.seed)
    write_world(world, args.output)
    print(f"Generated {len(world['items'])} items and {len(world['activities'])} activities at {args.output}")


if __name__ == "__main__":
    main()
