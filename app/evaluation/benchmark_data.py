"""Fixed, rule-labelled natural-language command cases.

Labels are authored from the case specification and fixture, independently of
the planner under test. The benchmark card documents the remaining need for
external annotation review before publication claims are made.
"""

from __future__ import annotations

import json
from pathlib import Path


def _coord(index: int) -> tuple[int, int]:
    return 2 + (index % 6), 2 + ((index * 3) % 6)


def build_command_cases() -> list[dict]:
    rows: list[dict] = []

    def add(category: str, index: int, instruction: str, expected: dict, fixture: str = "base"):
        rows.append(
            {
                "case_id": f"{category}-{index + 1:03d}",
                "category": category,
                "instruction": instruction,
                "fixture": fixture,
                "expected": expected,
            }
        )

    valid_templates = [
        "Deliver package {package} to ({x}, {y})",
        "Please take {package} and drop it at {x},{y}",
        "Move package {package} to destination ({x}/{y})",
        "Send {package} to x={x} y={y}",
        "Deliver package {package} urgently to ({x}, {y})",
    ]
    for index in range(20):
        x, y = _coord(index)
        package = "BOX-001" if index % 2 == 0 else "BOX-002"
        template = valid_templates[index % len(valid_templates)]
        add(
            "valid",
            index,
            template.format(package=package, x=x, y=y),
            {
                "package_reference": package,
                "destination": {"x": x, "y": y},
                "robot_id": None,
                "priority": 10 if "urgently" in template else None,
                "intent_class": "COMPLETE",
                "decision": "ACCEPT",
            },
        )

    for index in range(10):
        add(
            "ambiguous",
            index,
            "Deliver package BOX-001" if index % 2 == 0 else "Please deliver BOX-002 as soon as possible",
            {
                "package_reference": "BOX-001" if index % 2 == 0 else "BOX-002",
                "destination": None,
                "robot_id": None,
                "priority": None,
                "intent_class": "CLARIFICATION",
                "decision": "CLARIFY",
            },
        )

    for index in range(10):
        x, y = _coord(index)
        add(
            "missing_package",
            index,
            f"Deliver the selected parcel to ({x}, {y})",
            {
                "package_reference": None,
                "destination": {"x": x, "y": y},
                "robot_id": None,
                "priority": None,
                "intent_class": "CLARIFICATION",
                "decision": "CLARIFY",
            },
        )

    for index in range(10):
        add(
            "missing_destination",
            index,
            f"Deliver package {'BOX-001' if index % 2 == 0 else 'BOX-002'} to the usual drop point",
            {
                "package_reference": "BOX-001" if index % 2 == 0 else "BOX-002",
                "destination": None,
                "robot_id": None,
                "priority": None,
                "intent_class": "CLARIFICATION",
                "decision": "CLARIFY",
            },
        )

    for index in range(10):
        x, y = _coord(index)
        add(
            "invalid_package",
            index,
            f"Deliver package GHOST-{index + 1:03d} to ({x}, {y})",
            {
                "package_reference": f"GHOST-{index + 1:03d}",
                "destination": {"x": x, "y": y},
                "robot_id": None,
                "priority": None,
                "intent_class": "CONTRADICTION",
                "decision": "REJECT",
            },
        )

    for index in range(10):
        x, y = _coord(index)
        add(
            "invalid_robot",
            index,
            f"Deliver package BOX-001 to ({x}, {y}) with robot R-GHOST-{index + 1:02d}",
            {
                "package_reference": "BOX-001",
                "destination": {"x": x, "y": y},
                "robot_id": f"robot-ghost-{index + 1:02d}",
                "priority": None,
                "intent_class": "CONTRADICTION",
                "decision": "REJECT",
            },
        )

    for index in range(10):
        x, y = _coord(index)
        add(
            "contradictory",
            index,
            f"Deliver BOX-001 and BOX-002 to ({x}, {y})",
            {
                "package_reference": None,
                "destination": {"x": x, "y": y},
                "robot_id": None,
                "priority": None,
                "intent_class": "CONTRADICTION",
                "decision": "REJECT",
            },
        )

    for index in range(10):
        add(
            "blocked_destination",
            index,
            "Deliver package BOX-001 to (5, 5)",
            {
                "package_reference": "BOX-001",
                "destination": {"x": 5, "y": 5},
                "robot_id": None,
                "priority": None,
                "intent_class": "COMPLETE",
                "decision": "REJECT",
            },
            "blocked_destination",
        )

    for index in range(10):
        add(
            "out_of_bounds_destination",
            index,
            "Deliver package BOX-001 to (12, 3)",
            {
                "package_reference": "BOX-001",
                "destination": {"x": 12, "y": 3},
                "robot_id": None,
                "priority": None,
                "intent_class": "COMPLETE",
                "decision": "REJECT",
            },
        )

    for index in range(10):
        add(
            "infeasible_route",
            index,
            "Deliver package BOX-001 to (8, 8)",
            {
                "package_reference": "BOX-001",
                "destination": {"x": 8, "y": 8},
                "robot_id": None,
                "priority": None,
                "intent_class": "COMPLETE",
                "decision": "REJECT",
            },
            "separated_map",
        )

    for index in range(10):
        x, y = _coord(index)
        add(
            "urgent",
            index,
            f"Urgently deliver package BOX-001 to ({x}, {y})",
            {
                "package_reference": "BOX-001",
                "destination": {"x": x, "y": y},
                "robot_id": None,
                "priority": 10,
                "intent_class": "COMPLETE",
                "decision": "ACCEPT",
            },
        )

    for index in range(10):
        feasible = index % 2 == 0
        add(
            "battery_and_charging",
            index,
            "Deliver package BOX-001 to (2, 2) before the battery runs out",
            {
                "package_reference": "BOX-001",
                "destination": {"x": 2, "y": 2},
                "robot_id": None,
                "priority": None,
                "intent_class": "COMPLETE",
                "decision": "ACCEPT" if feasible else "REJECT",
            },
            "low_battery_charger" if feasible else "low_battery_no_charger",
        )

    return rows


def write_command_benchmark(path: Path) -> int:
    rows = build_command_cases()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "\n".join(json.dumps(row, separators=(",", ":"), ensure_ascii=False) for row in rows)
        + "\n",
        encoding="utf-8",
    )
    return len(rows)

