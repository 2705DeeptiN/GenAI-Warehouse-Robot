import json
import random
import time
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app import models
from app.constraints import ConstraintEngine
from app.operational import CHARGE_TARGET_PERCENT, LOW_BATTERY_THRESHOLD_PERCENT
from app.pathfinding import a_star, is_path_valid, ranked_route_candidates
from app.reservations import ReservationTable, TimedPath, time_expanded_a_star
from app.recovery import MissionRecoveryService
from app.schemas import (
    ActionType,
    ConstraintViolation,
    DynamicEventCreate,
    DynamicEventType,
    ExecutionEventCreate,
    Location,
    Plan,
    PlanAction,
    RandomEventRequest,
    RouteCandidateRead,
    ReservationRead,
    SimulationStepRequest,
    SimulationStepResponse,
    SimulationTickRequest,
    SimulationTickResponse,
)
from app.state import DomainError, WarehouseStateManager


class WarehouseSimulation:
    """Deterministic one-cell simulator with revalidation before every movement."""

    def __init__(
        self,
        state: WarehouseStateManager,
        constraints: ConstraintEngine,
        recovery: MissionRecoveryService | None = None,
    ):
        self.state = state
        self.constraints = constraints
        self.recovery = recovery

    def _load_plan(self, db: Session, mission: models.Mission, requested_id: str | None) -> Plan:
        plan_id = requested_id or mission.current_plan_version_id
        if not plan_id:
            raise DomainError("Mission has no persisted plan version", 409)
        plan_version = db.get(models.PlanVersion, plan_id)
        if not plan_version or plan_version.mission_id != mission.id:
            raise DomainError("Plan version was not found for this mission", 404)
        return Plan.model_validate(__import__("json").loads(plan_version.plan_json))

    @staticmethod
    def _charge_target(snapshot: dict[str, Any]) -> float:
        return float(snapshot["warehouse"].get("charge_target_percent", CHARGE_TARGET_PERCENT))

    @staticmethod
    def _candidate_read(candidate: Any) -> RouteCandidateRead:
        return RouteCandidateRead(
            label=candidate.label,
            path=[Location(x=x, y=y) for x, y in candidate.path],
            cost=candidate.cost,
            energy_cost=candidate.energy_cost,
            turns=candidate.turns,
            clearance_score=candidate.clearance_score,
            risk_penalty=candidate.risk_penalty,
            explored_nodes=candidate.explored_nodes,
            total_score=candidate.total_score,
            selected=candidate.selected,
            selection_reason=candidate.selection_reason,
        )

    @staticmethod
    def _nearest_station(
        snapshot: dict[str, Any],
        robot: models.Robot,
        *,
        max_energy: float | None = None,
    ) -> dict[str, Any] | None:
        candidates = []
        for station in snapshot["charging_stations"]:
            if station["status"] != "AVAILABLE" or station["available_slots"] <= 0:
                continue
            location = station["location"]
            route = a_star(
                snapshot,
                (robot.x, robot.y),
                (location["x"], location["y"]),
                robot.id,
            )
            required_energy = route.cost * robot.energy_per_cell
            if route.status == "FOUND" and (
                max_energy is None or required_energy <= max_energy + 1e-9
            ):
                candidates.append((route.cost, station))
        return min(candidates, key=lambda item: item[0])[1] if candidates else None

    @staticmethod
    def _charge_station_for_plan(snapshot: dict[str, Any], plan: Plan, robot: models.Robot) -> dict[str, Any] | None:
        target = float(snapshot["warehouse"].get("charge_target_percent", CHARGE_TARGET_PERCENT))
        if robot.battery_level >= target:
            return None
        for action in plan.actions:
            if action.action_type != ActionType.CHARGE:
                continue
            station = next(
                (
                    item
                    for item in snapshot["charging_stations"]
                    if (action.station_id and item["id"] == action.station_id)
                    or (action.location and item["location"] == action.location.model_dump())
                ),
                None,
            )
            if station and station["status"] == "AVAILABLE" and station["available_slots"] > 0:
                return station
        return None

    def _ensure_low_battery_plan(
        self,
        db: Session,
        mission: models.Mission,
        robot: models.Robot,
        plan: Plan,
        snapshot: dict[str, Any],
        operational_target: tuple[int, int],
    ) -> tuple[Plan, str | None]:
        if any(
            action.action_type == ActionType.CHARGE for action in plan.actions
        ):
            return plan, None
        route_to_target = a_star(
            snapshot,
            (robot.x, robot.y),
            operational_target,
            robot.id,
        )
        target_energy = (
            route_to_target.cost * robot.energy_per_cell
            if route_to_target.status == "FOUND"
            else float("inf")
        )
        needs_charge = (
            robot.battery_level <= LOW_BATTERY_THRESHOLD_PERCENT
            or target_energy > robot.battery_level + 1e-9
        )
        if not needs_charge:
            return plan, None
        station = self._nearest_station(snapshot, robot, max_energy=robot.battery_level)
        if not station:
            return plan, None
        # Preserve the authoritative mission phase. A charge inserted after pickup
        # must not replay the already-confirmed pickup action.
        remaining_actions = [
            action
            for action in plan.actions
            if not (
                mission.status != "ASSIGNED"
                and action.action_type == ActionType.PICKUP
            )
        ]
        revised = plan.model_copy(
            update={
                "state_version": snapshot["warehouse"]["state_version"],
                "actions": [
                    PlanAction(
                        action_type=ActionType.CHARGE,
                        station_id=station["id"],
                        location=Location(**station["location"]),
                        reason="Automatic nearest reachable charging recovery",
                    ),
                    *remaining_actions,
                ],
                "notes": [
                    *plan.notes,
                    "The simulator inserted a nearest reachable charging stop because the remaining route exceeded the available battery.",
                ],
            }
        )
        version = self.state.persist_plan(
            db,
            mission.id,
            revised.model_dump(mode="json"),
            [],
            snapshot["warehouse"]["state_version"],
            created_by="simulator-battery-recovery",
        )
        return revised, version.id

    def tick(self, db: Session, request: SimulationTickRequest) -> SimulationTickResponse:
        """Plan one warehouse tick with time-indexed reservations by default."""
        if request.reservation_mode == "sequential":
            return self._tick_sequential(db, request)
        return self._tick_reserved(db, request)

    def _tick_missions(self, db: Session, request: SimulationTickRequest) -> list[models.Mission]:
        self.state.require_warehouse(db, request.warehouse_id)
        query = select(models.Mission).where(
            models.Mission.warehouse_id == request.warehouse_id,
            models.Mission.status.not_in(["DELIVERED", "CANCELLED"]),
            models.Mission.assigned_robot_id.is_not(None),
            models.Mission.current_plan_version_id.is_not(None),
        )
        if request.mission_ids:
            query = query.where(models.Mission.id.in_(request.mission_ids))
        return db.scalars(query.order_by(models.Mission.created_at, models.Mission.id)).all()

    def _tick_sequential(
        self, db: Session, request: SimulationTickRequest
    ) -> SimulationTickResponse:
        """Retained sequential tick for the controlled safety comparison."""
        missions = self._tick_missions(db, request)
        results = []
        for mission in missions:
            if not mission.assigned_robot_id:
                continue
            results.append(
                self.step(
                    db,
                    SimulationStepRequest(
                        warehouse_id=request.warehouse_id,
                        mission_id=mission.id,
                        robot_id=mission.assigned_robot_id,
                        plan_version_id=mission.current_plan_version_id,
                    ),
                )
            )
        warehouse = self.state.require_warehouse(db, request.warehouse_id)
        return SimulationTickResponse(
            warehouse_id=request.warehouse_id,
            state_version=warehouse.state_version,
            results=results,
            reservation_mode="sequential",
        )

    @staticmethod
    def _mission_target(
        snapshot: dict[str, Any], mission: models.Mission, robot: models.Robot, plan: Plan
    ) -> tuple[int, int]:
        charge_station = WarehouseSimulation._charge_station_for_plan(snapshot, plan, robot)
        if charge_station:
            location = charge_station["location"]
            return location["x"], location["y"]
        if mission.status == "ASSIGNED":
            return mission.pickup_x, mission.pickup_y
        return mission.destination_x, mission.destination_y

    @staticmethod
    def _tick_priority(mission: models.Mission) -> tuple[int, Any, str]:
        return (-mission.priority, mission.created_at, mission.id)

    def _waiting_response(
        self,
        db: Session,
        warehouse_id: str,
        mission: models.Mission,
        robot: models.Robot,
        path: TimedPath | None,
        message: str,
    ) -> SimulationStepResponse:
        return SimulationStepResponse(
            status="WAITING",
            message=message,
            warehouse_id=warehouse_id,
            mission_id=mission.id,
            robot_id=robot.id,
            state_version=self.state.require_warehouse(db, warehouse_id).state_version,
            robot=self._robot_read(robot),
            path=[Location(x=x, y=y) for x, y in (path.cells if path else ())],
            plan_version_id=mission.current_plan_version_id,
        )

    def _yield_one_cell(
        self,
        db: Session,
        warehouse_id: str,
        mission: models.Mission,
        robot: models.Robot,
        target: tuple[int, int],
        reservations: ReservationTable,
    ) -> SimulationStepResponse | None:
        """Move a blocked robot to one safe adjacent cell to break a local deadlock."""
        snapshot = self.state.snapshot(db, warehouse_id)
        occupied = {
            (item["location"]["x"], item["location"]["y"])
            for item in snapshot["robots"]
            if item["id"] != robot.id
        }
        origin = (robot.x, robot.y)
        cells = {(item["x"], item["y"]): item for item in snapshot["cells"]}
        candidates = []
        for neighbor in (
            (origin[0] + 1, origin[1]),
            (origin[0], origin[1] + 1),
            (origin[0] - 1, origin[1]),
            (origin[0], origin[1] - 1),
        ):
            cell = cells.get(neighbor)
            if (
                not cell
                or cell.get("blocked")
                or cell.get("restricted")
                or neighbor in occupied
                or reservations.owner_at(1, neighbor) not in (None, robot.id)
            ):
                continue
            route = a_star(snapshot, neighbor, target, robot.id)
            candidates.append(
                (
                    0 if route.status == "FOUND" else 1,
                    route.cost if route.status == "FOUND" else abs(neighbor[0] - target[0]) + abs(neighbor[1] - target[1]),
                    neighbor,
                )
            )
        if not candidates or robot.battery_level < robot.energy_per_cell:
            return None
        destination = min(candidates)[2]
        event = self.state.record_execution_event(
            db,
            mission.id,
            ExecutionEventCreate(
                robot_id=robot.id,
                event_type="MOVE_PROGRESS",
                location=Location(x=destination[0], y=destination[1]),
                evidence={
                    "battery_level": robot.battery_level - robot.energy_per_cell,
                    "execution_state": "YIELDING_FOR_RESERVATION",
                    "current_path": [],
                    "target_location": {"x": target[0], "y": target[1]},
                    "reservation_yield": True,
                },
            ),
        )
        db.refresh(robot)
        return SimulationStepResponse(
            status="MOVED",
            message="Robot yielded one safe cell to clear a conflicting route reservation",
            warehouse_id=warehouse_id,
            mission_id=mission.id,
            robot_id=robot.id,
            state_version=event.state_version,
            robot=self._robot_read(robot),
            path=[Location(x=origin[0], y=origin[1]), Location(x=destination[0], y=destination[1])],
            plan_version_id=mission.current_plan_version_id,
        )

    def _tick_reserved(
        self, db: Session, request: SimulationTickRequest
    ) -> SimulationTickResponse:
        """Schedule robot paths against future vertex and edge reservations."""
        missions = self._tick_missions(db, request)
        if not missions:
            warehouse = self.state.require_warehouse(db, request.warehouse_id)
            return SimulationTickResponse(
                warehouse_id=request.warehouse_id,
                state_version=warehouse.state_version,
                reservation_mode="time_reservation",
            )

        # Insert necessary charge stops before computing the reservation snapshot.
        snapshot = self.state.snapshot(db, request.warehouse_id)
        by_robot = {robot["id"]: robot for robot in snapshot["robots"]}
        mission_robots: dict[str, tuple[models.Mission, models.Robot, Plan, tuple[int, int]]] = {}
        for mission in missions:
            if not mission.assigned_robot_id:
                continue
            robot = db.get(models.Robot, mission.assigned_robot_id)
            if not robot:
                continue
            plan = self._load_plan(db, mission, mission.current_plan_version_id)
            target = self._mission_target(snapshot, mission, robot, plan)
            plan, new_plan_id = self._ensure_low_battery_plan(
                db, mission, robot, plan, snapshot, target
            )
            if new_plan_id:
                mission.current_plan_version_id = new_plan_id
            mission_robots[robot.id] = (mission, robot, plan, self._mission_target(snapshot, mission, robot, plan))
        snapshot = self.state.snapshot(db, request.warehouse_id)
        by_robot = {robot["id"]: robot for robot in snapshot["robots"]}

        ranked = sorted(
            mission_robots.values(),
            key=lambda item: self._tick_priority(item[0]),
        )
        active_paths: dict[str, tuple[models.Mission, models.Robot, Plan, tuple[int, int]]] = {}
        static_robot_ids: set[str] = set()
        ordinary_step_ids: set[str] = set()
        horizon = 1
        for mission, robot, plan, target in ranked:
            start = (robot.x, robot.y)
            if robot.status == "CHARGING" or target == start:
                static_robot_ids.add(robot.id)
                continue
            # Distinguish a genuine map failure from a reservation conflict so
            # existing recovery still runs for blocked or unreachable routes.
            route_snapshot = dict(snapshot)
            route_snapshot["robots"] = [
                other
                for other in snapshot["robots"]
                if other["id"] == robot.id or other["id"] not in mission_robots
            ]
            map_route = a_star(route_snapshot, start, target, robot.id)
            if map_route.status != "FOUND":
                ordinary_step_ids.add(robot.id)
                static_robot_ids.add(robot.id)
                continue
            horizon = max(horizon, len(map_route.path) + len(ranked) + 2)
            active_paths[robot.id] = (mission, robot, plan, target)

        # Bound the time-expanded search for large generated worlds. Routes longer
        # than this are still safely stepped through by the next tick.
        horizon = min(horizon, 256)
        robot_start = {
            robot["id"]: (robot["location"]["x"], robot["location"]["y"])
            for robot in snapshot["robots"]
        }

        def make_table(held_stationary: set[str]) -> ReservationTable:
            table = ReservationTable(horizon=horizon)
            for robot_id, location in robot_start.items():
                table.reserve_start(robot_id, location)
                if robot_id not in active_paths or robot_id in held_stationary:
                    table.reserve_stationary(robot_id, location)
            return table

        timed_paths: dict[str, TimedPath] = {}
        failed_reservation_ids: set[str] = set()
        table = make_table(static_robot_ids)
        # If a route cannot be reserved, hold that robot and recompute. This avoids
        # allowing an earlier path to assume that a blocked robot will vacate.
        for _attempt in range(len(active_paths) + 1):
            table = make_table(static_robot_ids | failed_reservation_ids)
            timed_paths = {}
            newly_failed = None
            for mission, robot, _plan, target in ranked:
                if robot.id not in active_paths or robot.id in failed_reservation_ids:
                    continue
                route = time_expanded_a_star(
                    snapshot,
                    robot_start[robot.id],
                    target,
                    robot.id,
                    table,
                )
                if route is None or not table.reserve_path(robot.id, route.cells):
                    newly_failed = robot.id
                    break
                timed_paths[robot.id] = route
            if newly_failed is None:
                break
            failed_reservation_ids.add(newly_failed)

        # Plan dependencies so a robot leaving a cell is moved before another
        # robot enters that cell. Cycles (including edge swaps) wait safely.
        next_cells = {
            robot_id: path.next_cell for robot_id, path in timed_paths.items()
        }
        initial_occupant = {cell: robot_id for robot_id, cell in robot_start.items()}
        dependencies: dict[str, str] = {}
        cycle_ids: set[str] = set()
        for robot_id, destination in next_cells.items():
            origin = robot_start[robot_id]
            occupant = initial_occupant.get(destination)
            if destination == origin or occupant is None or occupant == robot_id:
                continue
            if occupant not in next_cells:
                cycle_ids.add(robot_id)
                if occupant in mission_robots:
                    cycle_ids.add(occupant)
            elif next_cells[occupant] == destination:
                cycle_ids.update((robot_id, occupant))
            else:
                dependencies[robot_id] = occupant

        move_order: list[str] = []
        pending = set(next_cells) - cycle_ids
        while pending:
            ready = sorted(
                (robot_id for robot_id in pending if dependencies.get(robot_id) not in pending),
                key=lambda robot_id: self._tick_priority(mission_robots[robot_id][0]),
            )
            if not ready:
                cycle_ids.update(pending)
                break
            for robot_id in ready:
                move_order.append(robot_id)
                pending.remove(robot_id)

        results: list[SimulationStepResponse] = []
        moved_or_stepped: set[str] = set()
        deadlock_resolved = False
        deadlock_detected = len(cycle_ids) >= 2 or len(failed_reservation_ids) >= 2
        for robot_id in sorted(ordinary_step_ids, key=lambda rid: self._tick_priority(mission_robots[rid][0])):
            mission, robot, _plan, _target = mission_robots[robot_id]
            results.append(
                self.step(
                    db,
                    SimulationStepRequest(
                        warehouse_id=request.warehouse_id,
                        mission_id=mission.id,
                        robot_id=robot.id,
                        plan_version_id=mission.current_plan_version_id,
                    ),
                )
            )
            moved_or_stepped.add(robot_id)

        for robot_id in move_order:
            if robot_id in moved_or_stepped:
                continue
            mission, robot, _plan, _target = mission_robots[robot_id]
            route = timed_paths.get(robot_id)
            if not route or route.next_cell == robot_start[robot_id]:
                results.append(
                    self._waiting_response(
                        db,
                        request.warehouse_id,
                        mission,
                        robot,
                        route,
                        "Waiting for a time-reserved route to become available",
                    )
                )
                moved_or_stepped.add(robot_id)
                continue
            results.append(
                self.step(
                    db,
                    SimulationStepRequest(
                        warehouse_id=request.warehouse_id,
                        mission_id=mission.id,
                        robot_id=robot.id,
                        plan_version_id=mission.current_plan_version_id,
                    ),
                    reserved_next_cell=route.next_cell,
                )
            )
            moved_or_stepped.add(robot_id)

        waiting_ids = (cycle_ids | failed_reservation_ids) & set(mission_robots)
        for robot_id in sorted(waiting_ids, key=lambda rid: self._tick_priority(mission_robots[rid][0])):
            if robot_id in moved_or_stepped or robot_id not in mission_robots:
                continue
            mission, robot, _plan, _target = mission_robots[robot_id]
            yielded = (
                self._yield_one_cell(
                    db,
                    request.warehouse_id,
                    mission,
                    robot,
                    _target,
                    table,
                )
                if deadlock_detected
                else None
            )
            if yielded:
                results.append(yielded)
                deadlock_resolved = True
            else:
                results.append(
                    self._waiting_response(
                        db,
                        request.warehouse_id,
                        mission,
                        robot,
                        timed_paths.get(robot_id),
                        "Waiting because another robot holds the next cell or edge reservation",
                    )
                )
            moved_or_stepped.add(robot_id)

        # Missions already at their current target still need to record pickup,
        # arrival, dropoff, or charge-complete events. They were held stationary
        # while the other paths were planned.
        for robot_id in sorted(static_robot_ids, key=lambda rid: self._tick_priority(mission_robots[rid][0])):
            if robot_id in ordinary_step_ids or robot_id in moved_or_stepped:
                continue
            mission, robot, _plan, _target = mission_robots[robot_id]
            results.append(
                self.step(
                    db,
                    SimulationStepRequest(
                        warehouse_id=request.warehouse_id,
                        mission_id=mission.id,
                        robot_id=robot.id,
                        plan_version_id=mission.current_plan_version_id,
                    ),
                )
            )
            moved_or_stepped.add(robot_id)

        warehouse = self.state.require_warehouse(db, request.warehouse_id)
        return SimulationTickResponse(
            warehouse_id=request.warehouse_id,
            state_version=warehouse.state_version,
            results=results,
            reservation_mode="time_reservation",
            reservations=[
                ReservationRead(
                    time_step=item["time_step"],
                    location=Location(x=item["location"][0], y=item["location"][1]),
                    from_location=(
                        Location(x=item["from_location"][0], y=item["from_location"][1])
                        if item.get("from_location")
                        else None
                    ),
                    robot_id=item["robot_id"],
                    kind=item["kind"],
                )
                for item in table.records()
            ],
            reservation_conflict_detected=bool(cycle_ids or failed_reservation_ids),
            deadlock_detected=deadlock_detected,
            deadlock_resolved=deadlock_resolved,
        )

    def step(
        self,
        db: Session,
        request: SimulationStepRequest,
        *,
        reserved_next_cell: tuple[int, int] | None = None,
    ) -> SimulationStepResponse:
        mission = db.get(models.Mission, request.mission_id)
        if not mission or mission.warehouse_id != request.warehouse_id:
            raise DomainError("Mission was not found in this warehouse", 404)
        robot = db.get(models.Robot, request.robot_id)
        if not robot or robot.warehouse_id != request.warehouse_id:
            raise DomainError("Robot was not found in this warehouse", 404)
        if mission.assigned_robot_id != robot.id:
            raise DomainError("Robot is not assigned to this mission", 409)
        if mission.status == "DELIVERED":
            return SimulationStepResponse(
                status="COMPLETED",
                message="Mission is already delivered",
                warehouse_id=request.warehouse_id,
                mission_id=mission.id,
                robot_id=robot.id,
                state_version=self.state.require_warehouse(db, request.warehouse_id).state_version,
                robot=self._robot_read(robot),
                plan_version_id=mission.current_plan_version_id,
            )

        loaded_plan_version_id = request.plan_version_id or mission.current_plan_version_id
        plan = self._load_plan(db, mission, loaded_plan_version_id)
        snapshot = self.state.snapshot(db, request.warehouse_id)
        if robot.status == "CHARGING":
            station_location = Location(x=robot.x, y=robot.y)
            event = self.state.record_execution_event(
                db,
                mission.id,
                ExecutionEventCreate(
                    robot_id=robot.id,
                    event_type="CHARGE_COMPLETED",
                    location=station_location,
                    evidence={
                        "battery_level": self._charge_target(snapshot),
                        "execution_state": "EXECUTING",
                        "current_path": [],
                        "target_location": None,
                    },
                ),
            )
            # Charging is a completed recovery action, not a standing waypoint.
            # Persist the remaining mission without the charge stop so a robot
            # at 99% after its first delivery cell does not return to the charger.
            completed_version = db.get(models.PlanVersion, loaded_plan_version_id)
            remaining_actions = list(plan.actions)
            station_at_location = next(
                (
                    station["id"]
                    for station in snapshot["charging_stations"]
                    if station["location"] == station_location.model_dump()
                ),
                None,
            )
            if (
                remaining_actions
                and remaining_actions[0].action_type == ActionType.CHARGE
                and (
                    remaining_actions[0].station_id is None
                    or remaining_actions[0].station_id == station_at_location
                )
            ):
                remaining_actions = remaining_actions[1:]
            next_plan_version_id = loaded_plan_version_id
            if completed_version and remaining_actions:
                retrieved_rules = json.loads(completed_version.retrieved_rules_json or "[]")
                continued_plan = plan.model_copy(
                    update={
                        "state_version": event.state_version,
                        "actions": remaining_actions,
                        "notes": [
                            *plan.notes,
                            "Charging completed; the completed charge stop was removed so delivery can continue.",
                        ],
                    }
                )
                next_plan_version = self.state.persist_plan(
                    db,
                    mission.id,
                    continued_plan.model_dump(mode="json"),
                    retrieved_rules,
                    event.state_version,
                    created_by="simulator-charge-complete",
                )
                next_plan_version_id = next_plan_version.id
            db.refresh(robot)
            return SimulationStepResponse(
                status="EVENT_RECORDED",
                message=f"Charging completed at {station_location.x},{station_location.y}; battery capped at {self._charge_target(snapshot):.0f}%",
                warehouse_id=request.warehouse_id,
                mission_id=mission.id,
                robot_id=robot.id,
                state_version=event.state_version,
                robot=self._robot_read(robot),
                plan_version_id=next_plan_version_id,
            )
        operational_target = (
            (mission.pickup_x, mission.pickup_y)
            if mission.status == "ASSIGNED"
            else (mission.destination_x, mission.destination_y)
        )
        plan, automatic_plan_version_id = self._ensure_low_battery_plan(
            db, mission, robot, plan, snapshot, operational_target
        )
        active_plan_version_id = automatic_plan_version_id or request.plan_version_id
        snapshot_robot = next(
            (item for item in snapshot["robots"] if item["id"] == robot.id),
            None,
        )
        stored_route = []
        if snapshot_robot:
            current_location = snapshot_robot["location"]
            stored_route = [
                (current_location["x"], current_location["y"]),
                *[
                    (item["x"], item["y"])
                    for item in snapshot_robot.get("current_path", [])
                ],
            ]
        if self.recovery and len(stored_route) > 1:
            route_valid, _route_reason = is_path_valid(
                snapshot,
                stored_route,
                robot.id,
                expected_start=stored_route[0],
            )
            if not route_valid:
                recovery_started = time.perf_counter()
                local = self.recovery.local_recover(
                    db,
                    mission.id,
                    robot.id,
                    request.plan_version_id,
                )
                self.recovery.record_local_result(
                    db,
                    local,
                    recovery_time_ms=(time.perf_counter() - recovery_started) * 1000,
                )
                if local.status in {"LOCAL_RECOVERED", "NO_CHANGE"}:
                    active_plan_version_id = local.plan_version_id or active_plan_version_id
                    plan = local.plan or self._load_plan(db, mission, local.plan_version_id)
                    snapshot = self.state.snapshot(db, request.warehouse_id)
                    db.refresh(robot)
                else:
                    self.state.transition_execution_state(db, mission.id, "PAUSED", force=True)
                    return SimulationStepResponse(
                        status="PAUSED",
                        message=local.message,
                        warehouse_id=request.warehouse_id,
                        mission_id=mission.id,
                        robot_id=robot.id,
                        state_version=snapshot["warehouse"]["state_version"],
                        robot=self._robot_read(robot),
                        validation=local.validation,
                        path=local.new_route,
                        route_candidates=local.route_candidates,
                        selected_route_label=(
                            next((item.label for item in local.route_candidates if item.selected), None)
                        ),
                        plan_version_id=active_plan_version_id,
                    )
        # Robot movement changes state_version. Rebase the persisted plan for this
        # segment, then validate the segment against the current authoritative state.
        segment_plan = plan.model_copy(update={"state_version": snapshot["warehouse"]["state_version"]})
        validation = self.constraints.validate_plan(
            db,
            request.warehouse_id,
            segment_plan,
            mission.id,
            robot.id,
            expected_state_version=snapshot["warehouse"]["state_version"],
        )
        if validation.status == "INVALID":
            if self.recovery:
                local = self.recovery.local_recover(
                    db,
                    mission.id,
                    robot.id,
                    request.plan_version_id,
                )
                if local.status in {"LOCAL_RECOVERED", "NO_CHANGE"}:
                    active_plan_version_id = local.plan_version_id or active_plan_version_id
                    plan = local.plan or self._load_plan(db, mission, local.plan_version_id)
                    snapshot = self.state.snapshot(db, request.warehouse_id)
                    segment_plan = plan.model_copy(update={"state_version": snapshot["warehouse"]["state_version"]})
                    validation = self.constraints.validate_plan(
                        db,
                        request.warehouse_id,
                        segment_plan,
                        mission.id,
                        robot.id,
                        expected_state_version=snapshot["warehouse"]["state_version"],
                    )
                else:
                    self.state.transition_execution_state(db, mission.id, "PAUSED", force=True)
                    return SimulationStepResponse(
                        status="PAUSED",
                        message=local.message,
                        warehouse_id=request.warehouse_id,
                        mission_id=mission.id,
                        robot_id=robot.id,
                        state_version=snapshot["warehouse"]["state_version"],
                        robot=self._robot_read(robot),
                        validation=local.validation or validation,
                        path=local.new_route,
                        route_candidates=local.route_candidates,
                        selected_route_label=(
                            next((item.label for item in local.route_candidates if item.selected), None)
                        ),
                        plan_version_id=active_plan_version_id,
                    )
            if validation.status == "INVALID":
                self.state.transition_execution_state(db, mission.id, "PAUSED", force=True)
                return SimulationStepResponse(
                    status="PAUSED",
                    message="Movement paused because the current plan is unsafe or infeasible",
                    warehouse_id=request.warehouse_id,
                    mission_id=mission.id,
                    robot_id=robot.id,
                    state_version=snapshot["warehouse"]["state_version"],
                    robot=self._robot_read(robot),
                    validation=validation,
                    plan_version_id=active_plan_version_id,
                )

        self.state.transition_execution_state(db, mission.id, "EXECUTING", force=True)

        charge_station = self._charge_station_for_plan(snapshot, plan, robot)
        if charge_station:
            target = (charge_station["location"]["x"], charge_station["location"]["y"])
            phase = "CHARGE"
        elif mission.status == "ASSIGNED":
            target = (mission.pickup_x, mission.pickup_y)
            phase = "PICKUP"
        else:
            target = (mission.destination_x, mission.destination_y)
            phase = "DESTINATION"
        current = (robot.x, robot.y)
        candidate_routes = ranked_route_candidates(
            snapshot,
            current,
            target,
            robot.id,
            energy_per_cell=robot.energy_per_cell,
        )
        route_candidate_reads = [self._candidate_read(candidate) for candidate in candidate_routes]
        selected_candidate = next(
            (candidate for candidate in candidate_routes if candidate.selected),
            candidate_routes[0] if candidate_routes else None,
        )
        route = a_star(snapshot, current, target, robot.id) if selected_candidate is None else None
        if selected_candidate is None and route.status != "FOUND":
            validation.status = "INVALID"
            validation.violations.append(
                ConstraintViolation(
                    constraint_type="PATH_FEASIBILITY",
                    affected_action=None,
                    location=Location(x=target[0], y=target[1]),
                    reason=route.reason or "Route became blocked",
                    severity="ERROR",
                )
            )
            return SimulationStepResponse(
                status="PAUSED",
                message="Movement paused because the route is blocked",
                warehouse_id=request.warehouse_id,
                mission_id=mission.id,
                robot_id=robot.id,
                state_version=snapshot["warehouse"]["state_version"],
                robot=self._robot_read(robot),
                validation=validation,
                plan_version_id=active_plan_version_id,
            )

        route_path = selected_candidate.path if selected_candidate is not None else route.path
        selected_route_label = selected_candidate.label if selected_candidate is not None else None

        if reserved_next_cell is not None:
            if (
                reserved_next_cell == current
                or abs(reserved_next_cell[0] - current[0]) + abs(reserved_next_cell[1] - current[1]) != 1
            ):
                return self._waiting_response(
                    db,
                    request.warehouse_id,
                    mission,
                    robot,
                    None,
                    "Reserved movement is no longer adjacent to the robot's live position",
                )
            reserved_tail = a_star(snapshot, reserved_next_cell, target, robot.id)
            if reserved_tail.status != "FOUND":
                return self._waiting_response(
                    db,
                    request.warehouse_id,
                    mission,
                    robot,
                    None,
                    "Reserved movement became unavailable before the simulator applied it",
                )
            route_path = [current, *reserved_tail.path]

        if len(route_path) == 1:
            if phase == "CHARGE":
                event = self.state.record_execution_event(
                    db,
                    mission.id,
                    ExecutionEventCreate(
                        robot_id=robot.id,
                        event_type="CHARGE_STARTED",
                        location=Location(x=robot.x, y=robot.y),
                        evidence={
                            "execution_state": "CHARGING",
                            "current_path": [],
                            "target_location": {"x": target[0], "y": target[1]},
                        },
                    ),
                )
            elif mission.status == "ASSIGNED":
                event = self.state.record_execution_event(
                    db,
                    mission.id,
                    ExecutionEventCreate(
                        robot_id=robot.id,
                        event_type="PICKUP_SUCCESS",
                        location=Location(x=robot.x, y=robot.y),
                        evidence={"execution_state": "CARRYING", "current_path": [], "target_location": None},
                    ),
                )
            elif mission.status == "IN_TRANSIT":
                event = self.state.record_execution_event(
                    db,
                    mission.id,
                    ExecutionEventCreate(
                        robot_id=robot.id,
                        event_type="ARRIVED_DESTINATION",
                        location=Location(x=robot.x, y=robot.y),
                        evidence={"execution_state": "ARRIVED", "current_path": [], "target_location": None},
                    ),
                )
            elif mission.status == "ARRIVED_DESTINATION":
                event = self.state.record_execution_event(
                    db,
                    mission.id,
                    ExecutionEventCreate(
                        robot_id=robot.id,
                        event_type="DROPOFF_SUCCESS",
                        location=Location(x=robot.x, y=robot.y),
                        evidence={"execution_state": "IDLE", "current_path": [], "target_location": None},
                    ),
                )
            else:
                event = self.state.record_execution_event(
                    db,
                    mission.id,
                    ExecutionEventCreate(
                        robot_id=robot.id,
                        event_type="MOVE_PROGRESS",
                        location=Location(x=robot.x, y=robot.y),
                        evidence={"execution_state": phase, "current_path": [], "target_location": {"x": target[0], "y": target[1]}},
                    ),
                )
            db.refresh(robot)
            return SimulationStepResponse(
                status="COMPLETED" if mission.status == "DELIVERED" else "EVENT_RECORDED",
                message=f"Simulator recorded {event.event_type}",
                warehouse_id=request.warehouse_id,
                mission_id=mission.id,
                robot_id=robot.id,
                state_version=event.state_version,
                robot=self._robot_read(robot),
                validation=validation,
                path=[Location(x=x, y=y) for x, y in route_path],
                route_candidates=route_candidate_reads,
                selected_route_label=selected_route_label,
                plan_version_id=active_plan_version_id,
            )

        next_cell = route_path[1]
        energy = robot.energy_per_cell
        if robot.battery_level < energy:
            validation.status = "INVALID"
            validation.violations.append(
                ConstraintViolation(
                    constraint_type="BATTERY",
                    affected_action=None,
                    location=Location(x=next_cell[0], y=next_cell[1]),
                    reason="Robot cannot safely spend the energy required for the next cell",
                    severity="ERROR",
                )
            )
            return SimulationStepResponse(
                status="PAUSED",
                message="Movement paused because battery is insufficient for the next cell",
                warehouse_id=request.warehouse_id,
                mission_id=mission.id,
                robot_id=robot.id,
                state_version=snapshot["warehouse"]["state_version"],
                robot=self._robot_read(robot),
                validation=validation,
                path=[Location(x=x, y=y) for x, y in route_path],
                route_candidates=route_candidate_reads,
                selected_route_label=selected_route_label,
                plan_version_id=active_plan_version_id,
            )
        # The robot has already entered route.path[1]; persist only future cells.
        remaining = route_path[2:]
        new_battery = robot.battery_level - energy
        event = self.state.record_execution_event(
            db,
            mission.id,
            ExecutionEventCreate(
                robot_id=robot.id,
                event_type="MOVE_PROGRESS",
                location=Location(x=next_cell[0], y=next_cell[1]),
                evidence={
                    "battery_level": new_battery,
                    "execution_state": f"MOVING_TO_{phase}",
                    "current_path": [{"x": x, "y": y} for x, y in remaining],
                    "target_location": {"x": target[0], "y": target[1]},
                },
            ),
        )
        db.refresh(robot)
        return SimulationStepResponse(
            status="MOVED",
            message="Robot moved exactly one grid cell",
            warehouse_id=request.warehouse_id,
            mission_id=mission.id,
            robot_id=robot.id,
            state_version=event.state_version,
            robot=self._robot_read(robot),
            validation=validation,
            path=[Location(x=x, y=y) for x, y in route_path],
            route_candidates=route_candidate_reads,
            selected_route_label=selected_route_label,
            plan_version_id=active_plan_version_id,
        )

    def random_event(self, db: Session, request: RandomEventRequest) -> models.DynamicEnvironmentEvent:
        rng = random.Random(request.seed)
        snapshot = self.state.snapshot(db, request.warehouse_id)
        occupied = {
            (robot["location"]["x"], robot["location"]["y"])
            for robot in snapshot["robots"]
        }
        blocked = {(cell["x"], cell["y"]) for cell in snapshot["cells"] if cell["blocked"]}
        floor = [
            (cell["x"], cell["y"])
            for cell in snapshot["cells"]
            if not cell["blocked"] and not cell["restricted"] and (cell["x"], cell["y"]) not in occupied
        ]
        choices = []
        if floor:
            choices.append("OBSTACLE_ADDED")
        if blocked:
            choices.append("OBSTACLE_REMOVED")
        if snapshot["robots"]:
            choices.append("BATTERY_CHANGED")
        if snapshot["charging_stations"]:
            choices.append("CHARGING_STATION_CHANGED")
        if not choices:
            raise DomainError("No procedural event can be generated for this warehouse", 409)
        event_type = rng.choice(choices)
        if event_type == "OBSTACLE_ADDED":
            location = rng.choice(floor)
            payload = DynamicEventCreate(
                event_type=DynamicEventType.OBSTACLE_ADDED,
                location=Location(x=location[0], y=location[1]),
                details={"generated_by": "procedural", "seed": request.seed},
                source="procedural",
            )
        elif event_type == "OBSTACLE_REMOVED":
            location = rng.choice(list(blocked))
            payload = DynamicEventCreate(
                event_type=DynamicEventType.OBSTACLE_REMOVED,
                location=Location(x=location[0], y=location[1]),
                details={"generated_by": "procedural", "seed": request.seed},
                source="procedural",
            )
        elif event_type == "BATTERY_CHANGED":
            robot = rng.choice(snapshot["robots"])
            payload = DynamicEventCreate(
                event_type=DynamicEventType.BATTERY_CHANGED,
                robot_id=robot["id"],
                details={
                    "battery_level": round(rng.uniform(10, 100), 2),
                    "generated_by": "procedural",
                    "seed": request.seed,
                },
                source="procedural",
            )
        else:
            station = rng.choice(snapshot["charging_stations"])
            payload = DynamicEventCreate(
                event_type=DynamicEventType.CHARGING_STATION_CHANGED,
                charging_station_id=station["id"],
                details={
                    "status": rng.choice(["AVAILABLE", "DISABLED"]),
                    "available_slots": 0,
                    "generated_by": "procedural",
                    "seed": request.seed,
                },
                source="procedural",
            )
        return self.state.record_dynamic_event(db, request.warehouse_id, payload)

    @staticmethod
    def _robot_read(robot: models.Robot):
        from app.main import _robot_read

        return _robot_read(robot)
