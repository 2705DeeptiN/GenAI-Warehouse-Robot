from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app import models
from app.pathfinding import a_star, ranked_route_candidates
from app.schemas import (
    ActionType,
    ConstraintValidationResult,
    ConstraintViolation,
    Location,
    Plan,
)
from app.state import DomainError, WarehouseStateManager
from app.operational import CHARGE_TARGET_PERCENT


class ConstraintEngine:
    """Independent plan validators used by both APIs and the simulator."""

    def __init__(self, state: WarehouseStateManager):
        self.state = state

    def _violation(
        self,
        constraint_type: str,
        reason: str,
        action_index: int | None = None,
        location: tuple[int, int] | None = None,
        severity: str = "ERROR",
    ) -> ConstraintViolation:
        return ConstraintViolation(
            constraint_type=constraint_type,
            reason=reason,
            affected_action=action_index,
            location=Location(x=location[0], y=location[1]) if location else None,
            severity=severity,
        )

    def validate_action_validity(
        self, plan: Plan, snapshot: dict[str, Any], mission: models.Mission | None
    ) -> list[ConstraintViolation]:
        violations = []
        packages = {package["id"]: package for package in snapshot["packages"]}
        stations = {station["id"]: station for station in snapshot["charging_stations"]}
        if mission and plan.mission_id != mission.id:
            violations.append(self._violation("ACTION_VALIDITY", "Plan mission does not match the requested mission"))
        requires_pickup = mission is None or mission.status == "ASSIGNED"
        requires_dropoff = mission is None or mission.status != "DELIVERED"
        seen_pickup = not requires_pickup
        seen_dropoff = False
        for index, action in enumerate(plan.actions):
            if action.action_type == ActionType.PICKUP:
                if not requires_pickup:
                    violations.append(self._violation("ACTION_VALIDITY", "PICKUP was already completed", index))
                if seen_pickup or seen_dropoff:
                    violations.append(self._violation("ACTION_VALIDITY", "PICKUP is out of sequence", index))
                seen_pickup = True
                if not action.package_id or action.package_id not in packages:
                    violations.append(self._violation("ACTION_VALIDITY", "PICKUP package is not authoritative", index))
                elif not action.location:
                    violations.append(self._violation("ACTION_VALIDITY", "PICKUP requires a location", index))
                elif action.location.model_dump() != packages[action.package_id]["pickup_location"]:
                    violations.append(self._violation("ACTION_VALIDITY", "PICKUP location does not match package state", index))
            elif action.action_type == ActionType.DROPOFF:
                if not seen_pickup or seen_dropoff:
                    violations.append(self._violation("ACTION_VALIDITY", "DROPOFF is out of sequence", index))
                seen_dropoff = True
                if not action.package_id or action.package_id not in packages:
                    violations.append(self._violation("ACTION_VALIDITY", "DROPOFF package is not authoritative", index))
                elif not action.location:
                    violations.append(self._violation("ACTION_VALIDITY", "DROPOFF requires a location", index))
                elif mission and action.location.model_dump() != {
                    "x": mission.destination_x,
                    "y": mission.destination_y,
                }:
                    violations.append(self._violation("ACTION_VALIDITY", "DROPOFF location does not match mission destination", index))
            elif action.action_type == ActionType.MOVE and not action.location:
                violations.append(self._violation("ACTION_VALIDITY", "MOVE requires a destination", index))
            elif action.action_type == ActionType.CHARGE:
                station = stations.get(action.station_id) if action.station_id else None
                if not station and action.location:
                    station = next(
                        (
                            candidate
                            for candidate in stations.values()
                            if candidate["location"] == action.location.model_dump()
                        ),
                        None,
                    )
                if not station:
                    violations.append(self._violation("ACTION_VALIDITY", "CHARGE station is not authoritative", index))
                elif not action.location:
                    violations.append(self._violation("ACTION_VALIDITY", "CHARGE requires a routable station location", index))
                elif action.location and action.location.model_dump() != station["location"]:
                    violations.append(self._violation("ACTION_VALIDITY", "CHARGE location does not match station state", index))
            elif action.action_type == ActionType.WAIT and not action.wait_seconds:
                violations.append(self._violation("ACTION_VALIDITY", "WAIT requires a positive duration", index))
        if requires_pickup and not seen_pickup:
            violations.append(self._violation("ACTION_VALIDITY", "Plan has no PICKUP action"))
        if requires_dropoff and not seen_dropoff:
            violations.append(self._violation("ACTION_VALIDITY", "Plan has no DROPOFF action"))
        return violations

    def validate_path_feasibility(
        self,
        plan: Plan,
        snapshot: dict[str, Any],
        robot: dict[str, Any] | None,
    ) -> tuple[list[ConstraintViolation], dict[str, list[Location]], dict[str, Any]]:
        violations = []
        paths: dict[str, list[Location]] = {}
        metrics: dict[str, Any] = {"path_cost": 0.0, "energy_cost": 0.0, "alternatives": {}, "route_candidates": {}}
        if not robot:
            return [self._violation("PATH_FEASIBILITY", "No authoritative robot is available")], paths, metrics
        current = robot["location"]
        start = (current["x"], current["y"])
        for index, action in enumerate(plan.actions):
            if not action.location:
                continue
            goal = (action.location.x, action.location.y)
            candidates = ranked_route_candidates(
                snapshot,
                start,
                goal,
                robot["id"],
                energy_per_cell=float(robot.get("energy_per_cell", 1.0)),
            )
            if not candidates:
                result = a_star(snapshot, start, goal, robot["id"])
                violations.append(
                    self._violation(
                        "PATH_FEASIBILITY",
                        result.reason or "No safe path exists",
                        index,
                        goal,
                    )
                )
                continue
            metrics["route_candidates"][str(index)] = [
                {
                    "label": candidate.label,
                    "path": [{"x": x, "y": y} for x, y in candidate.path],
                    "cost": candidate.cost,
                    "energy_cost": candidate.energy_cost,
                    "turns": candidate.turns,
                    "clearance_score": candidate.clearance_score,
                    "risk_penalty": candidate.risk_penalty,
                    "explored_nodes": candidate.explored_nodes,
                    "total_score": candidate.total_score,
                    "selected": candidate.selected,
                    "selection_reason": candidate.selection_reason,
                }
                for candidate in candidates
            ]
            selected = candidates[0]
            metrics["alternatives"][str(index)] = [
                candidate.path for candidate in candidates if not candidate.selected
            ]
            paths[f"action-{index}"] = [Location(x=x, y=y) for x, y in selected.path]
            metrics["path_cost"] += selected.cost
            metrics["energy_cost"] += selected.energy_cost
            start = goal
        return violations, paths, metrics

    def validate_battery(
        self,
        plan: Plan,
        robot: dict[str, Any] | None,
        paths: dict[str, list[Location]],
        snapshot: dict[str, Any],
    ) -> list[ConstraintViolation]:
        if not robot:
            return [self._violation("BATTERY", "No authoritative robot is available")]
        available = float(robot["battery_level"])
        consumption = float(robot.get("energy_per_cell", 1.0))
        violations = []
        stations = {station["id"]: station for station in snapshot["charging_stations"]}
        required = 0.0
        has_charge_action = any(action.action_type == ActionType.CHARGE for action in plan.actions)
        if available <= 10.0 and not has_charge_action:
            violations.append(
                self._violation(
                    "BATTERY",
                    "Robot is at or below 10% battery and the plan has no reachable charging stop",
                )
            )
        for index, action in enumerate(plan.actions):
            path = paths.get(f"action-{index}")
            if path:
                segment_cost = max(0, len(path) - 1) * consumption
                required += segment_cost
                if segment_cost > available:
                    reason = (
                        f"Charging station requires {segment_cost:.2f}% battery to reach but robot has {available:.2f}%"
                        if action.action_type == ActionType.CHARGE
                        else f"Action requires {segment_cost:.2f}% battery but robot has {available:.2f}%"
                    )
                    violations.append(
                        self._violation(
                            "BATTERY",
                            reason,
                            index,
                            (path[-1].x, path[-1].y),
                        )
                    )
                available -= segment_cost
            if action.action_type == ActionType.CHARGE:
                station = stations.get(action.station_id) if action.station_id else None
                if not station and action.location:
                    station = next(
                        (
                            candidate
                            for candidate in stations.values()
                            if candidate["location"] == action.location.model_dump()
                        ),
                        None,
                    )
                if station and station["status"] == "AVAILABLE" and station["available_slots"] > 0:
                    available = float(snapshot["warehouse"].get("charge_target_percent", CHARGE_TARGET_PERCENT))
        if violations:
            return violations
        return []

    def validate_priority(
        self, plan: Plan, mission: models.Mission | None
    ) -> list[ConstraintViolation]:
        if not mission or mission.priority < 8:
            return []
        pickup_index = next(
            (index for index, action in enumerate(plan.actions) if action.action_type == ActionType.PICKUP),
            len(plan.actions),
        )
        waits = [
            index
            for index, action in enumerate(plan.actions[:pickup_index])
            if action.action_type == ActionType.WAIT
        ]
        if waits:
            return [
                self._violation(
                    "PRIORITY",
                    "Urgent missions cannot wait before pickup",
                    waits[0],
                )
            ]
        return []

    def validate_safety(
        self,
        plan: Plan,
        snapshot: dict[str, Any],
        robot: dict[str, Any] | None,
    ) -> list[ConstraintViolation]:
        violations = []
        if robot and robot["status"] in {"OFFLINE", "FAULT"}:
            violations.append(self._violation("SAFETY", f"Robot is not operational: {robot['status']}"))
        stations = {station["id"]: station for station in snapshot["charging_stations"]}
        for index, action in enumerate(plan.actions):
            if action.action_type != ActionType.CHARGE:
                continue
            station = stations.get(action.station_id) if action.station_id else None
            if station and (station["status"] != "AVAILABLE" or station["available_slots"] <= 0):
                violations.append(self._violation("SAFETY", "Charging station is unavailable", index, (station["location"]["x"], station["location"]["y"])))
        return violations

    def validate_collision(
        self, snapshot: dict[str, Any], paths: dict[str, list[Location]], robot_id: str | None
    ) -> list[ConstraintViolation]:
        locations = {}
        violations = []
        for robot in snapshot["robots"]:
            location = robot["location"]
            coordinate = (location["x"], location["y"])
            if coordinate in locations:
                violations.append(self._violation("COLLISION", "Two robots occupy the same cell", location=coordinate))
            locations[coordinate] = robot["id"]
        occupied = {coordinate for coordinate, owner in locations.items() if owner != robot_id}
        for path in paths.values():
            for location in path[1:]:
                if (location.x, location.y) in occupied:
                    violations.append(self._violation("COLLISION", "Planned path enters another robot's cell", location=(location.x, location.y)))
        return violations

    def validate_plan(
        self,
        db: Session,
        warehouse_id: str,
        plan: Plan,
        mission_id: str | None = None,
        robot_id: str | None = None,
        expected_state_version: int | None = None,
    ) -> ConstraintValidationResult:
        snapshot = self.state.snapshot(db, warehouse_id)
        mission = db.get(models.Mission, mission_id or plan.mission_id)
        if mission and mission.warehouse_id != warehouse_id:
            mission = None
        selected_robot_id = robot_id or plan.robot_id or (mission.assigned_robot_id if mission else None)
        robot = next(
            (item for item in snapshot["robots"] if item["id"] == selected_robot_id),
            None,
        )
        violations: list[ConstraintViolation] = []
        if robot and mission and robot.get("max_payload_weight") is not None:
            package = next(
                (item for item in snapshot["packages"] if item["id"] == mission.package_id),
                None,
            )
            if package and float(package.get("weight", 0.0)) > float(robot["max_payload_weight"]):
                violations.append(
                    self._violation(
                        "CAPACITY",
                        f"Package weight {package['weight']:.2f} exceeds robot payload limit {robot['max_payload_weight']:.2f}",
                    )
                )
        if plan.state_version != snapshot["warehouse"]["state_version"]:
            violations.append(
                self._violation(
                    "STATE_VERSION",
                    "Plan was generated against a stale warehouse state version",
                )
            )
        if expected_state_version is not None and expected_state_version != snapshot["warehouse"]["state_version"]:
            violations.append(
                self._violation(
                    "STATE_VERSION",
                    "Expected state version does not match authoritative state",
                )
            )
        violations.extend(self.validate_action_validity(plan, snapshot, mission))
        path_violations, paths, metrics = self.validate_path_feasibility(plan, snapshot, robot)
        violations.extend(path_violations)
        violations.extend(self.validate_battery(plan, robot, paths, snapshot))
        violations.extend(self.validate_priority(plan, mission))
        violations.extend(self.validate_safety(plan, snapshot, robot))
        violations.extend(self.validate_collision(snapshot, paths, selected_robot_id))
        return ConstraintValidationResult(
            status="INVALID" if any(item.severity == "ERROR" for item in violations) else "VALID",
            warehouse_id=warehouse_id,
            mission_id=mission.id if mission else plan.mission_id,
            robot_id=selected_robot_id,
            plan_state_version=plan.state_version,
            validated_state_version=snapshot["warehouse"]["state_version"],
            violations=violations,
            paths=paths,
            metrics=metrics,
        )
