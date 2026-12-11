"""Robot allocation estimates computed from live warehouse state and A* paths."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal

from app.pathfinding import a_star


AllocationStrategy = Literal[
    "highest_battery",
    "nearest_available",
    "minimum_completion_time",
    "energy_aware",
]


@dataclass(frozen=True)
class AllocationEstimate:
    robot_id: str
    strategy: str
    pickup_distance: float
    delivery_distance: float
    estimated_time: float
    estimated_energy: float
    required_charge: bool
    feasible: bool
    rejection_reason: str | None = None


def estimate_candidates(snapshot: dict[str, Any], package: dict[str, Any]) -> list[AllocationEstimate]:
    pickup = package["pickup_location"]
    destination = package["destination"]
    estimates = []
    for robot in snapshot["robots"]:
        if robot["status"] != "AVAILABLE" or robot.get("current_mission_id"):
            continue
        if int(robot.get("current_load", 0)) >= int(robot.get("carrying_capacity", 1)):
            continue
        max_weight = robot.get("max_payload_weight")
        if max_weight is not None and float(package.get("weight", 0.0)) > float(max_weight):
            estimates.append(
                AllocationEstimate(
                    robot_id=robot["id"],
                    strategy="",
                    pickup_distance=float("inf"),
                    delivery_distance=float("inf"),
                    estimated_time=float("inf"),
                    estimated_energy=float("inf"),
                    required_charge=False,
                    feasible=False,
                    rejection_reason=(
                        f"Package weight {package.get('weight')} exceeds configured robot payload limit {max_weight}"
                    ),
                )
            )
            continue
        current = robot["location"]
        first = a_star(
            snapshot,
            (current["x"], current["y"]),
            (pickup["x"], pickup["y"]),
            robot["id"],
        )
        second = a_star(
            snapshot,
            (pickup["x"], pickup["y"]),
            (destination["x"], destination["y"]),
            robot["id"],
        )
        if first.status != "FOUND" or second.status != "FOUND":
            estimates.append(
                AllocationEstimate(
                    robot_id=robot["id"],
                    strategy="",
                    pickup_distance=float("inf"),
                    delivery_distance=float("inf"),
                    estimated_time=float("inf"),
                    estimated_energy=float("inf"),
                    required_charge=False,
                    feasible=False,
                    rejection_reason="No A* path to pickup or destination",
                )
            )
            continue
        energy_per_cell = float(robot.get("energy_per_cell", 1.0))
        movement_energy = (first.cost + second.cost) * energy_per_cell
        battery = float(robot["battery_level"])
        requires_charge = movement_energy > battery
        feasible = movement_energy <= battery
        reason = None
        total_distance = first.cost + second.cost
        if requires_charge:
            # A charge-assisted estimate must use an actually reachable station and
            # leave enough capacity after charging for the remaining route.
            charge_target = float(snapshot["warehouse"].get("charge_target_percent", 100.0))
            station_options = []
            for station in snapshot.get("charging_stations", []):
                if station["status"] != "AVAILABLE" or station["available_slots"] <= 0:
                    continue
                location = station["location"]
                route_to_station = a_star(
                    snapshot,
                    (current["x"], current["y"]),
                    (location["x"], location["y"]),
                    robot["id"],
                )
                route_from_station_to_pickup = a_star(
                    snapshot,
                    (location["x"], location["y"]),
                    (pickup["x"], pickup["y"]),
                    robot["id"],
                )
                if route_to_station.status != "FOUND" or route_from_station_to_pickup.status != "FOUND":
                    continue
                after_station_energy = (
                    route_from_station_to_pickup.cost + second.cost
                ) * energy_per_cell
                to_station_energy = route_to_station.cost * energy_per_cell
                if to_station_energy <= battery and after_station_energy <= charge_target:
                    station_options.append(
                        (
                            to_station_energy + after_station_energy,
                            route_to_station.cost + route_from_station_to_pickup.cost + second.cost,
                        )
                    )
            if station_options:
                movement_energy, total_distance = min(station_options)
                feasible = True
            else:
                reason = "Insufficient battery and no feasible reachable charging station"
        speed = max(float(robot.get("movement_speed", 1.0)), 1e-9)
        estimates.append(
            AllocationEstimate(
                robot_id=robot["id"],
                strategy="",
                pickup_distance=first.cost,
                delivery_distance=second.cost,
                estimated_time=total_distance / speed,
                estimated_energy=movement_energy,
                required_charge=requires_charge,
                feasible=feasible,
                rejection_reason=reason,
            )
        )
    return estimates


def choose_robot(
    snapshot: dict[str, Any],
    package: dict[str, Any],
    strategy: AllocationStrategy,
) -> tuple[str | None, list[AllocationEstimate]]:
    estimates = estimate_candidates(snapshot, package)
    feasible = [item for item in estimates if item.feasible]
    robots = {item["id"]: item for item in snapshot["robots"]}
    if strategy == "highest_battery":
        # Preserve the stated baseline: select by battery alone, then measure any
        # infeasibility or charging recovery in the actual simulator run.
        feasible = estimates
        key = lambda item: (-float(robots[item.robot_id]["battery_level"]), item.robot_id)
    elif strategy == "nearest_available":
        feasible = estimates
        key = lambda item: (item.pickup_distance, item.robot_id)
    elif strategy == "minimum_completion_time":
        feasible = estimates
        key = lambda item: (item.estimated_time, item.robot_id)
    elif strategy == "energy_aware":
        key = lambda item: (
            item.estimated_energy,
            item.estimated_time,
            float(robots[item.robot_id]["battery_level"]),
            item.robot_id,
        )
    else:
        raise ValueError(f"Unknown allocation strategy: {strategy}")
    selected = min(feasible, key=key).robot_id if feasible else None
    return selected, estimates

