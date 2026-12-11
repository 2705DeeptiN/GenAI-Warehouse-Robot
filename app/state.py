import json
from collections.abc import Iterable
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import Select, desc, select
from sqlalchemy.orm import Session

from app import models
from app.schemas import (
    AssignmentCreate,
    ChargingStationCreate,
    DynamicEventCreate,
    ExecutionEventCreate,
    ExecutionEventType,
    GridCellCreate,
    Location,
    MissionCreate,
    PackageCreate,
    RobotCreate,
    WarehouseCreate,
)


class DomainError(Exception):
    def __init__(self, message: str, status_code: int = 409):
        super().__init__(message)
        self.message = message
        self.status_code = status_code


def _json(value: Any) -> str:
    return json.dumps(value, separators=(",", ":"), sort_keys=True, default=str)


def _dict(value: str | None) -> dict[str, Any]:
    if not value:
        return {}
    return json.loads(value)


class WarehouseStateManager:
    """The only service allowed to mutate authoritative warehouse state."""

    _execution_transitions = {
        "CREATED": {"PLANNING", "PAUSED", "FAILED"},
        "PLANNING": {"VALIDATING", "PAUSED", "FAILED"},
        "VALIDATING": {"READY", "REPLANNING", "PAUSED", "FAILED"},
        "READY": {"EXECUTING", "REPLANNING", "PAUSED", "FAILED"},
        "EXECUTING": {"PAUSED", "REPLANNING", "COMPLETED", "FAILED"},
        "PAUSED": {"REPLANNING", "EXECUTING", "FAILED"},
        "REPLANNING": {"REVALIDATING", "PAUSED", "FAILED"},
        "REVALIDATING": {"RESUMED", "PAUSED", "FAILED"},
        "RESUMED": {"EXECUTING", "COMPLETED", "PAUSED"},
        "COMPLETED": set(),
        "FAILED": set(),
    }

    def require_warehouse(self, db: Session, warehouse_id: str) -> models.Warehouse:
        warehouse = db.get(models.Warehouse, warehouse_id)
        if not warehouse:
            raise DomainError(f"Warehouse {warehouse_id} was not found", 404)
        return warehouse

    def _check_location(self, warehouse: models.Warehouse, location: Location) -> None:
        if location.x >= warehouse.width or location.y >= warehouse.height:
            raise DomainError(
                f"Location ({location.x}, {location.y}) is outside the warehouse grid", 422
            )

    def _bump(self, warehouse: models.Warehouse) -> int:
        warehouse.state_version += 1
        return warehouse.state_version

    def transition_execution_state(
        self, db: Session, mission_id: str, target: str, *, force: bool = False
    ) -> models.Mission:
        mission = db.get(models.Mission, mission_id)
        if not mission:
            raise DomainError(f"Mission {mission_id} was not found", 404)
        current = mission.execution_state or "CREATED"
        if current != target and not force and target not in self._execution_transitions.get(current, set()):
            raise DomainError(
                f"Mission execution state cannot transition from {current} to {target}",
                409,
            )
        mission.execution_state = target
        db.commit()
        db.refresh(mission)
        return mission

    def create_warehouse(self, db: Session, payload: WarehouseCreate) -> models.Warehouse:
        warehouse = models.Warehouse(
            name=payload.name,
            width=payload.width,
            height=payload.height,
            charge_target_percent=payload.charge_target_percent,
        )
        db.add(warehouse)
        db.flush()
        for x in range(payload.width):
            for y in range(payload.height):
                db.add(models.GridCell(warehouse_id=warehouse.id, x=x, y=y))
        db.commit()
        db.refresh(warehouse)
        return warehouse

    def create_grid_cell(
        self, db: Session, warehouse_id: str, payload: GridCellCreate
    ) -> models.GridCell:
        warehouse = self.require_warehouse(db, warehouse_id)
        self._check_location(warehouse, Location(x=payload.x, y=payload.y))
        cell = db.scalar(
            select(models.GridCell).where(
                models.GridCell.warehouse_id == warehouse_id,
                models.GridCell.x == payload.x,
                models.GridCell.y == payload.y,
            )
        )
        if cell:
            raise DomainError("A grid cell already exists at that location")
        cell = models.GridCell(
            warehouse_id=warehouse_id,
            x=payload.x,
            y=payload.y,
            cell_type=payload.cell_type,
            blocked=payload.blocked,
            restricted=payload.restricted,
            metadata_json=_json(payload.metadata),
        )
        db.add(cell)
        self._bump(warehouse)
        db.commit()
        db.refresh(cell)
        return cell

    def create_robot(self, db: Session, warehouse_id: str, payload: RobotCreate) -> models.Robot:
        warehouse = self.require_warehouse(db, warehouse_id)
        self._check_location(warehouse, payload.location)
        if db.scalar(
            select(models.Robot).where(
                models.Robot.warehouse_id == warehouse_id, models.Robot.name == payload.name
            )
        ):
            raise DomainError(f"Robot name {payload.name!r} is already in use")
        robot = models.Robot(
            warehouse_id=warehouse_id,
            name=payload.name,
            x=payload.location.x,
            y=payload.location.y,
            initial_x=payload.location.x,
            initial_y=payload.location.y,
            battery_level=payload.battery_level,
            movement_speed=payload.movement_speed,
            energy_model=payload.energy_model,
            energy_per_cell=payload.energy_per_cell,
            carrying_capacity=payload.carrying_capacity,
            max_payload_weight=payload.max_payload_weight,
        )
        db.add(robot)
        self._bump(warehouse)
        db.commit()
        db.refresh(robot)
        return robot

    def reset_warehouse(self, db: Session, warehouse_id: str) -> dict[str, Any]:
        """Return one warehouse to a clean simulation state without deleting its records."""
        warehouse = self.require_warehouse(db, warehouse_id)
        robots = db.scalars(
            select(models.Robot).where(models.Robot.warehouse_id == warehouse_id)
        ).all()
        packages = db.scalars(
            select(models.Package).where(models.Package.warehouse_id == warehouse_id)
        ).all()
        missions = db.scalars(
            select(models.Mission).where(models.Mission.warehouse_id == warehouse_id)
        ).all()
        assignments = db.scalars(
            select(models.RobotAssignment)
            .join(models.Mission, models.Mission.id == models.RobotAssignment.mission_id)
            .where(models.Mission.warehouse_id == warehouse_id)
        ).all()
        cells = db.scalars(
            select(models.GridCell).where(models.GridCell.warehouse_id == warehouse_id)
        ).all()
        stations = db.scalars(
            select(models.ChargingStation).where(models.ChargingStation.warehouse_id == warehouse_id)
        ).all()

        for cell in cells:
            # Generated shelves are stable; temporary obstacles and restrictions are removed.
            cell.blocked = cell.cell_type == "shelf"
            cell.restricted = False

        for station in stations:
            station.status = "AVAILABLE"
            station.available_slots = station.capacity

        for assignment in assignments:
            if assignment.status == "ACTIVE":
                assignment.status = "RESET"
                assignment.unassigned_at = datetime.now(timezone.utc)

        for robot in robots:
            robot.x = robot.initial_x if robot.initial_x is not None else robot.x
            robot.y = robot.initial_y if robot.initial_y is not None else robot.y
            robot.battery_level = 100.0
            robot.current_load = 0
            robot.status = "AVAILABLE"
            robot.current_mission_id = None
            robot.execution_state = "IDLE"
            robot.current_path_json = "[]"
            robot.target_x = None
            robot.target_y = None

        for package in packages:
            package.status = "READY"

        for mission in missions:
            mission.assigned_robot_id = None
            mission.status = "CREATED"
            mission.execution_state = "CREATED"
            mission.current_plan_version_id = None
            mission.actual_state_json = _json(
                {"last_event": "RESET", "simulator_confirmed": False}
            )
            db.add(
                models.DeliveryTracking(
                    mission_id=mission.id,
                    status="RESET",
                    location_x=None,
                    location_y=None,
                    details_json=_json({"source": "operator-reset"}),
                )
            )

        version = self._bump(warehouse)
        event = models.DynamicEnvironmentEvent(
            warehouse_id=warehouse_id,
            event_type="WAREHOUSE_OPERATIONAL_CHANGE",
            details_json=_json({"operation": "RESET_SIMULATION"}),
            affected_cells_json=_json([]),
            previous_state_json=_json(
                {"robots": len(robots), "packages": len(packages), "missions": len(missions)}
            ),
            new_state_json=_json(
                {
                    "robots_battery": 100,
                    "packages_status": "READY",
                    "temporary_cells": "cleared",
                }
            ),
            state_version=version,
            source="operator-ui",
        )
        db.add(event)
        db.commit()
        return {
            "warehouse_id": warehouse_id,
            "state_version": version,
            "robots_reset": len(robots),
            "packages_reset": len(packages),
            "missions_reset": len(missions),
            "message": "Warehouse simulation reset: robots are at their starting cells with 100% battery and packages are READY.",
        }

    def delete_warehouse(self, db: Session, warehouse_id: str) -> dict[str, str]:
        """Delete a warehouse and every persisted record that belongs to its scenario."""
        warehouse = self.require_warehouse(db, warehouse_id)
        missions = db.scalars(
            select(models.Mission).where(models.Mission.warehouse_id == warehouse_id)
        ).all()
        mission_ids = [mission.id for mission in missions]

        if mission_ids:
            for model in (
                models.RobotAssignment,
                models.MissionExecutionEvent,
                models.DeliveryTracking,
                models.PlanVersion,
                models.MissionRecoveryEvent,
            ):
                rows = db.scalars(
                    select(model).where(model.mission_id.in_(mission_ids))
                ).all()
                for row in rows:
                    db.delete(row)
            for mission in missions:
                db.delete(mission)

        for model in (
            models.GridCell,
            models.Robot,
            models.Package,
            models.ChargingStation,
            models.DynamicEnvironmentEvent,
            models.KnowledgeDocument,
            models.WarehousePolicy,
        ):
            rows = db.scalars(
                select(model).where(model.warehouse_id == warehouse_id)
            ).all()
            for row in rows:
                db.delete(row)

        warehouse_name = warehouse.name
        db.delete(warehouse)
        db.commit()
        return {
            "warehouse_id": warehouse_id,
            "name": warehouse_name,
            "message": f'Warehouse "{warehouse_name}" was deleted.',
        }

    def create_package(self, db: Session, warehouse_id: str, payload: PackageCreate) -> models.Package:
        warehouse = self.require_warehouse(db, warehouse_id)
        destination = payload.destination or payload.pickup_location
        self._check_location(warehouse, payload.pickup_location)
        self._check_location(warehouse, destination)
        for label, location in (("pickup", payload.pickup_location), ("destination", destination)):
            cell = db.scalar(
                select(models.GridCell).where(
                    models.GridCell.warehouse_id == warehouse_id,
                    models.GridCell.x == location.x,
                    models.GridCell.y == location.y,
                )
            )
            if cell and (cell.blocked or cell.restricted):
                raise DomainError(f"Package {label} location cannot be blocked or restricted", 422)
        if db.scalar(
            select(models.Package).where(
                models.Package.warehouse_id == warehouse_id,
                models.Package.reference == payload.reference,
            )
        ):
            raise DomainError(f"Package reference {payload.reference!r} is already in use")
        package = models.Package(
            warehouse_id=warehouse_id,
            reference=payload.reference,
            weight=payload.weight,
            pickup_x=payload.pickup_location.x,
            pickup_y=payload.pickup_location.y,
            destination_x=destination.x,
            destination_y=destination.y,
            sender_reference=payload.sender_reference or "operator",
        )
        db.add(package)
        self._bump(warehouse)
        db.commit()
        db.refresh(package)
        return package

    def create_charging_station(
        self, db: Session, warehouse_id: str, payload: ChargingStationCreate
    ) -> models.ChargingStation:
        warehouse = self.require_warehouse(db, warehouse_id)
        self._check_location(warehouse, payload.location)
        slots = payload.capacity if payload.available_slots is None else payload.available_slots
        if slots > payload.capacity:
            raise DomainError("available_slots cannot exceed capacity", 422)
        station = models.ChargingStation(
            warehouse_id=warehouse_id,
            name=payload.name,
            x=payload.location.x,
            y=payload.location.y,
            capacity=payload.capacity,
            available_slots=slots,
            status=payload.status,
        )
        db.add(station)
        self._bump(warehouse)
        db.commit()
        db.refresh(station)
        return station

    def create_mission(
        self, db: Session, warehouse_id: str, payload: MissionCreate
    ) -> models.Mission:
        warehouse = self.require_warehouse(db, warehouse_id)
        package = db.get(models.Package, payload.package_id)
        if not package or package.warehouse_id != warehouse_id:
            raise DomainError(f"Package {payload.package_id} was not found in this warehouse", 404)
        if package.status not in {"READY", "RESERVED"}:
            raise DomainError(f"Package {package.reference} is not available for a new mission")
        destination = payload.destination or Location(x=package.destination_x, y=package.destination_y)
        self._check_location(warehouse, destination)
        package.status = "RESERVED"
        # A package created with pickup-only information receives its real
        # delivery destination when the mission is created from the instruction.
        package.destination_x = destination.x
        package.destination_y = destination.y
        mission = models.Mission(
            warehouse_id=warehouse_id,
            package_id=package.id,
            pickup_x=package.pickup_x,
            pickup_y=package.pickup_y,
            destination_x=destination.x,
            destination_y=destination.y,
            priority=payload.priority,
            sender_reference=payload.sender_reference or package.sender_reference,
            actual_state_json=_json({"last_event": "CREATED", "simulator_confirmed": False}),
        )
        db.add(mission)
        db.flush()
        db.add(
            models.DeliveryTracking(
                mission_id=mission.id,
                status="CREATED",
                details_json=_json({"source": "api"}),
            )
        )
        self._bump(warehouse)
        db.commit()
        db.refresh(mission)
        return mission

    def update_mission_destination(
        self, db: Session, mission_id: str, destination: Location
    ) -> models.Mission:
        """Change a not-yet-started mission and its package destination together."""
        mission = db.get(models.Mission, mission_id)
        if not mission:
            raise DomainError(f"Mission {mission_id} was not found", 404)
        if mission.status not in {"CREATED", "ASSIGNED"}:
            raise DomainError(
                "A mission destination cannot change after pickup has started; create a new mission instead",
                409,
            )
        warehouse = self.require_warehouse(db, mission.warehouse_id)
        self._check_location(warehouse, destination)
        package = db.get(models.Package, mission.package_id)
        if not package:
            raise DomainError(f"Package {mission.package_id} was not found", 404)
        if (mission.destination_x, mission.destination_y) == (destination.x, destination.y):
            return mission
        mission.destination_x = destination.x
        mission.destination_y = destination.y
        package.destination_x = destination.x
        package.destination_y = destination.y
        self._bump(warehouse)
        db.commit()
        db.refresh(mission)
        return mission

    def assign_robot(
        self, db: Session, mission_id: str, payload: AssignmentCreate
    ) -> models.RobotAssignment:
        mission = db.get(models.Mission, mission_id)
        if not mission:
            raise DomainError(f"Mission {mission_id} was not found", 404)
        warehouse = self.require_warehouse(db, mission.warehouse_id)
        if mission.status not in {"CREATED", "ASSIGNED"}:
            raise DomainError(f"Mission cannot be assigned while it is {mission.status}")
        robot = db.get(models.Robot, payload.robot_id)
        if not robot or robot.warehouse_id != mission.warehouse_id:
            raise DomainError(f"Robot {payload.robot_id} was not found in this warehouse", 404)
        if robot.current_mission_id and robot.current_mission_id != mission_id:
            raise DomainError(f"Robot {robot.name} is already assigned to another mission")
        if robot.status not in {"AVAILABLE", "BUSY"}:
            raise DomainError(f"Robot {robot.name} is not assignable while it is {robot.status}")
        active = db.scalar(
            select(models.RobotAssignment).where(
                models.RobotAssignment.mission_id == mission_id,
                models.RobotAssignment.status == "ACTIVE",
            )
        )
        if active:
            return active
        assignment = models.RobotAssignment(mission_id=mission_id, robot_id=robot.id)
        db.add(assignment)
        mission.assigned_robot_id = robot.id
        mission.status = "ASSIGNED"
        robot.current_mission_id = mission.id
        robot.status = "BUSY"
        self._bump(warehouse)
        db.commit()
        db.refresh(assignment)
        return assignment

    def reassign_robot(self, db: Session, mission_id: str, robot_id: str) -> models.RobotAssignment:
        mission = db.get(models.Mission, mission_id)
        if not mission:
            raise DomainError(f"Mission {mission_id} was not found", 404)
        if mission.status not in {"CREATED", "ASSIGNED"}:
            raise DomainError("A mission can only be reassigned before pickup", 409)
        warehouse = self.require_warehouse(db, mission.warehouse_id)
        replacement = db.get(models.Robot, robot_id)
        if not replacement or replacement.warehouse_id != mission.warehouse_id:
            raise DomainError(f"Robot {robot_id} was not found in this warehouse", 404)
        if replacement.current_mission_id and replacement.current_mission_id != mission_id:
            raise DomainError(f"Robot {replacement.name} is already assigned to another mission")
        if replacement.status not in {"AVAILABLE", "BUSY"}:
            raise DomainError(f"Robot {replacement.name} is not assignable while it is {replacement.status}")
        active = db.scalar(
            select(models.RobotAssignment).where(
                models.RobotAssignment.mission_id == mission_id,
                models.RobotAssignment.status == "ACTIVE",
            )
        )
        if active and active.robot_id == replacement.id:
            return active
        if active:
            previous = db.get(models.Robot, active.robot_id)
            if previous:
                previous.current_mission_id = None
                if previous.status == "BUSY":
                    previous.status = "AVAILABLE"
            active.status = "REASSIGNED"
            active.unassigned_at = datetime.now(timezone.utc)
        assignment = models.RobotAssignment(mission_id=mission_id, robot_id=replacement.id)
        db.add(assignment)
        mission.assigned_robot_id = replacement.id
        mission.status = "ASSIGNED"
        replacement.current_mission_id = mission.id
        replacement.status = "BUSY"
        self._bump(warehouse)
        db.commit()
        db.refresh(assignment)
        return assignment

    def record_execution_event(
        self, db: Session, mission_id: str, payload: ExecutionEventCreate
    ) -> models.MissionExecutionEvent:
        mission = db.get(models.Mission, mission_id)
        if not mission:
            raise DomainError(f"Mission {mission_id} was not found", 404)
        if payload.source != "simulator" or not payload.simulator_confirmed:
            raise DomainError("Mission execution events must be simulator-confirmed", 422)
        robot = db.get(models.Robot, payload.robot_id)
        if not robot or robot.warehouse_id != mission.warehouse_id:
            raise DomainError(f"Robot {payload.robot_id} was not found in this warehouse", 404)
        if mission.assigned_robot_id != robot.id:
            raise DomainError("The event robot is not assigned to this mission")
        assignment = db.scalar(
            select(models.RobotAssignment).where(
                models.RobotAssignment.mission_id == mission_id,
                models.RobotAssignment.robot_id == robot.id,
                models.RobotAssignment.status == "ACTIVE",
            )
        )
        if not assignment:
            raise DomainError("A mission must have an active robot assignment")
        warehouse = self.require_warehouse(db, mission.warehouse_id)
        package = db.get(models.Package, mission.package_id)
        if not package:
            raise DomainError("Mission package is missing from authoritative state", 500)
        location = payload.location
        evidence = dict(payload.evidence)
        if "battery_level" in evidence:
            battery = float(evidence["battery_level"])
            if not 0 <= battery <= 100:
                raise DomainError("battery_level must be between 0 and 100", 422)
            robot.battery_level = battery
        if "execution_state" in evidence:
            robot.execution_state = str(evidence["execution_state"])
        if "current_path" in evidence:
            robot.current_path_json = _json(evidence["current_path"])
        if "target_location" in evidence:
            target = evidence["target_location"]
            robot.target_x = target.get("x") if target else None
            robot.target_y = target.get("y") if target else None
        event = models.MissionExecutionEvent(
            mission_id=mission_id,
            robot_id=robot.id,
            event_type=payload.event_type.value,
            evidence_json=_json(evidence),
            source=payload.source,
            simulator_confirmed=payload.simulator_confirmed,
            state_version=0,
        )

        if payload.event_type == ExecutionEventType.PICKUP_SUCCESS:
            if mission.status != "ASSIGNED":
                raise DomainError("PICKUP_SUCCESS is only valid for an assigned mission")
            if location and (location.x, location.y) != (mission.pickup_x, mission.pickup_y):
                raise DomainError("PICKUP_SUCCESS must be confirmed at the pickup location")
            if robot.current_load >= robot.carrying_capacity:
                raise DomainError("Robot carrying capacity would be exceeded")
            package.status = "PICKED_UP"
            robot.current_load += 1
            mission.status = "PICKUP_CONFIRMED"
            mission.actual_state_json = _json(
                {"last_event": "PICKUP_SUCCESS", "simulator_confirmed": True}
            )
            mission.execution_state = "EXECUTING"
            track_status = "PICKUP_CONFIRMED"
        elif payload.event_type == ExecutionEventType.MOVE_PROGRESS:
            if mission.status not in {"ASSIGNED", "PICKUP_CONFIRMED", "IN_TRANSIT"}:
                raise DomainError("MOVE_PROGRESS requires an assigned or active mission")
            if not location:
                raise DomainError("MOVE_PROGRESS requires the robot location")
            self._check_location(warehouse, location)
            robot.x, robot.y = location.x, location.y
            if mission.status in {"PICKUP_CONFIRMED", "IN_TRANSIT"}:
                mission.status = "IN_TRANSIT"
                track_status = "IN_TRANSIT"
            else:
                track_status = "ASSIGNED"
            mission.actual_state_json = _json(
                {"last_event": "MOVE_PROGRESS", "simulator_confirmed": True}
            )
            mission.execution_state = "EXECUTING"
        elif payload.event_type == ExecutionEventType.ARRIVED_DESTINATION:
            if mission.status != "IN_TRANSIT":
                raise DomainError("ARRIVED_DESTINATION requires simulator-confirmed movement")
            if not location or (location.x, location.y) != (mission.destination_x, mission.destination_y):
                raise DomainError("ARRIVED_DESTINATION must match the mission destination")
            robot.x, robot.y = location.x, location.y
            mission.status = "ARRIVED_DESTINATION"
            mission.actual_state_json = _json(
                {"last_event": "ARRIVED_DESTINATION", "simulator_confirmed": True}
            )
            mission.execution_state = "EXECUTING"
            track_status = "ARRIVED_DESTINATION"
        elif payload.event_type == ExecutionEventType.DROPOFF_SUCCESS:
            if mission.status != "ARRIVED_DESTINATION":
                raise DomainError(
                    "DROPOFF_SUCCESS requires a prior simulator-confirmed destination arrival"
                )
            if not location or (location.x, location.y) != (mission.destination_x, mission.destination_y):
                raise DomainError("DROPOFF_SUCCESS must match the mission destination")
            mission.status = "DELIVERED"
            package.status = "DELIVERED"
            robot.x, robot.y = location.x, location.y
            robot.current_load = max(0, robot.current_load - 1)
            robot.current_mission_id = None
            robot.status = "AVAILABLE"
            assignment.status = "COMPLETED"
            assignment.unassigned_at = datetime.now(timezone.utc)
            mission.actual_state_json = _json(
                {
                    "last_event": "DROPOFF_SUCCESS",
                    "dropoff_confirmed": True,
                    "simulator_confirmed": True,
                }
            )
            mission.execution_state = "COMPLETED"
            robot.current_path_json = "[]"
            robot.target_x = None
            robot.target_y = None
            robot.execution_state = "IDLE"
            track_status = "DELIVERED"
        elif payload.event_type == ExecutionEventType.CHARGE_STARTED:
            robot.status = "CHARGING"
            track_status = "CHARGE_STARTED"
        elif payload.event_type == ExecutionEventType.CHARGE_COMPLETED:
            robot.status = "BUSY"
            track_status = "CHARGE_COMPLETED"
        else:
            track_status = "WAITED"

        db.add(event)
        db.flush()
        event.state_version = self._bump(warehouse)
        db.add(
            models.DeliveryTracking(
                mission_id=mission.id,
                status=track_status,
                location_x=location.x if location else robot.x,
                location_y=location.y if location else robot.y,
                execution_event_id=event.id,
                details_json=_json({"simulator_confirmed": True}),
            )
        )
        db.commit()
        db.refresh(event)
        return event

    def record_dynamic_event(
        self, db: Session, warehouse_id: str, payload: DynamicEventCreate
    ) -> models.DynamicEnvironmentEvent:
        warehouse = self.require_warehouse(db, warehouse_id)
        if payload.location:
            self._check_location(warehouse, payload.location)
        locations = list(payload.locations)
        if payload.location and not locations:
            locations = [payload.location]
        for location in locations:
            self._check_location(warehouse, location)
        details = dict(payload.details)
        if payload.robot_id:
            details["robot_id"] = payload.robot_id
        if payload.charging_station_id:
            details["charging_station_id"] = payload.charging_station_id
        if payload.package_id:
            details["package_id"] = payload.package_id

        affected_cells: list[dict[str, int]] = []
        previous_state: dict[str, Any] = {}
        new_state: dict[str, Any] = {}

        cell_event = payload.event_type.value in {
            "OBSTACLE_ADDED",
            "OBSTACLE_REMOVED",
            "AISLE_BLOCKED",
            "AISLE_OPENED",
            "RESTRICTED_REGION_ADDED",
            "RESTRICTED_REGION_REMOVED",
        }
        if cell_event:
            if not locations:
                raise DomainError("Cell and region events require one or more locations", 422)
            should_block = payload.event_type.value in {"OBSTACLE_ADDED", "AISLE_BLOCKED"}
            should_restrict = payload.event_type.value == "RESTRICTED_REGION_ADDED"
            for target in locations:
                cell = db.scalar(
                    select(models.GridCell).where(
                        models.GridCell.warehouse_id == warehouse_id,
                        models.GridCell.x == target.x,
                        models.GridCell.y == target.y,
                    )
                )
                if not cell:
                    raise DomainError(f"The location ({target.x}, {target.y}) is not a grid cell", 404)
                key = f"{target.x},{target.y}"
                previous_state[key] = {"blocked": cell.blocked, "restricted": cell.restricted}
                cell.blocked = should_block if payload.event_type.value in {
                    "OBSTACLE_ADDED", "OBSTACLE_REMOVED", "AISLE_BLOCKED", "AISLE_OPENED"
                } else cell.blocked
                cell.restricted = should_restrict if payload.event_type.value in {
                    "RESTRICTED_REGION_ADDED", "RESTRICTED_REGION_REMOVED"
                } else cell.restricted
                new_state[key] = {"blocked": cell.blocked, "restricted": cell.restricted}
                affected_cells.append({"x": target.x, "y": target.y})
        elif payload.event_type.value in {"ROBOT_STATE_CHANGED", "BATTERY_CHANGED"}:
            if not payload.robot_id:
                raise DomainError("Robot state and battery events require robot_id", 422)
            robot = db.get(models.Robot, payload.robot_id)
            if not robot or robot.warehouse_id != warehouse_id:
                raise DomainError("The event robot was not found", 404)
            previous_state = {
                "status": robot.status,
                "battery_level": robot.battery_level,
                "location": {"x": robot.x, "y": robot.y},
            }
            if "status" in details:
                robot.status = str(details["status"])
            if "battery_level" in details:
                battery = float(details["battery_level"])
                if not 0 <= battery <= 100:
                    raise DomainError("battery_level must be between 0 and 100", 422)
                robot.battery_level = battery
            if payload.location:
                robot.x, robot.y = payload.location.x, payload.location.y
            new_state = {
                "status": robot.status,
                "battery_level": robot.battery_level,
                "location": {"x": robot.x, "y": robot.y},
            }
        elif payload.event_type.value == "CHARGING_STATION_CHANGED":
            if not payload.charging_station_id:
                raise DomainError("Charging station events require charging_station_id", 422)
            station = db.get(models.ChargingStation, payload.charging_station_id)
            if not station or station.warehouse_id != warehouse_id:
                raise DomainError("The charging station was not found", 404)
            previous_state = {
                "status": station.status,
                "available_slots": station.available_slots,
            }
            if "status" in details:
                station.status = str(details["status"])
            if "available_slots" in details:
                slots = int(details["available_slots"])
                if not 0 <= slots <= station.capacity:
                    raise DomainError("available_slots is outside the station capacity", 422)
                station.available_slots = slots
            new_state = {
                "status": station.status,
                "available_slots": station.available_slots,
            }
        elif payload.event_type.value == "URGENT_TASK_CREATED":
            if not payload.package_id:
                raise DomainError("URGENT_TASK_CREATED requires package_id", 422)
            package = db.get(models.Package, payload.package_id)
            if not package or package.warehouse_id != warehouse_id:
                raise DomainError("The urgent-task package was not found", 404)
            existing = db.scalar(
                select(models.Mission).where(
                    models.Mission.package_id == package.id,
                    models.Mission.status.not_in(["DELIVERED", "CANCELLED"]),
                )
            )
            if existing:
                raise DomainError("The package already has an active mission")
            urgent_mission = self.create_mission(
                db,
                warehouse_id,
                MissionCreate(package_id=package.id, priority=10),
            )
            details["mission_id"] = urgent_mission.id
            previous_state = {"package_status": "READY"}
            new_state = {"package_status": package.status, "mission_id": urgent_mission.id, "priority": 10}

        if affected_cells:
            affected_coordinates = {(item["x"], item["y"]) for item in affected_cells}
            paused_missions: list[str] = []
            robots = db.scalars(
                select(models.Robot).where(models.Robot.warehouse_id == warehouse_id)
            ).all()
            for robot in robots:
                route_value = json.loads(robot.current_path_json or "[]")
                if isinstance(route_value, dict):
                    route_value = route_value.get("path", [])
                route_coordinates = {
                    (item.get("x"), item.get("y"))
                    for item in route_value
                    if isinstance(item, dict)
                }
                if not route_coordinates.intersection(affected_coordinates):
                    continue
                robot.execution_state = "PAUSED"
                if robot.current_mission_id:
                    active_mission = db.get(models.Mission, robot.current_mission_id)
                    if active_mission and active_mission.status not in {"DELIVERED", "CANCELLED"}:
                        active_mission.execution_state = "PAUSED"
                        paused_missions.append(active_mission.id)
            if paused_missions:
                details["paused_mission_ids"] = paused_missions

        event = models.DynamicEnvironmentEvent(
            warehouse_id=warehouse_id,
            event_type=payload.event_type.value,
            x=payload.location.x if payload.location else None,
            y=payload.location.y if payload.location else None,
            details_json=_json(details),
            affected_cells_json=_json(affected_cells),
            previous_state_json=_json(previous_state),
            new_state_json=_json(new_state),
            state_version=self._bump(warehouse),
            source=payload.source,
        )
        db.add(event)
        db.commit()
        db.refresh(event)
        return event

    def persist_plan(
        self,
        db: Session,
        mission_id: str,
        plan: dict[str, Any],
        retrieved_rules: list[dict[str, Any]],
        state_version: int,
        created_by: str = "planner",
    ) -> models.PlanVersion:
        mission = db.get(models.Mission, mission_id)
        if not mission:
            raise DomainError(f"Mission {mission_id} was not found", 404)
        latest = db.scalar(
            select(models.PlanVersion)
            .where(models.PlanVersion.mission_id == mission_id)
            .order_by(desc(models.PlanVersion.version_number))
        )
        version = (latest.version_number + 1) if latest else 1
        plan_version = models.PlanVersion(
            mission_id=mission_id,
            version_number=version,
            plan_json=_json(plan),
            retrieved_rules_json=_json(retrieved_rules),
            state_version=state_version,
            created_by=created_by,
        )
        db.add(plan_version)
        db.flush()
        mission.current_plan_version_id = plan_version.id
        db.commit()
        db.refresh(plan_version)
        return plan_version

    def create_recovery_event(
        self,
        db: Session,
        mission_id: str,
        *,
        trigger_event_id: str | None,
        old_environment_version: int,
        new_environment_version: int,
        original_route: list[dict[str, int]],
        new_route: list[dict[str, int]],
        violation_type: str,
        recovery_strategy: str,
        llm_invoked: bool,
        revision_count: int,
        recovery_time_ms: float,
        additional_path_cost: float,
        final_outcome: str,
        details: dict[str, Any],
    ) -> models.MissionRecoveryEvent:
        if not db.get(models.Mission, mission_id):
            raise DomainError(f"Mission {mission_id} was not found", 404)
        event = models.MissionRecoveryEvent(
            mission_id=mission_id,
            trigger_event_id=trigger_event_id,
            old_environment_version=old_environment_version,
            new_environment_version=new_environment_version,
            original_route_json=_json(original_route),
            new_route_json=_json(new_route),
            violation_type=violation_type,
            recovery_strategy=recovery_strategy,
            llm_invoked=llm_invoked,
            revision_count=revision_count,
            recovery_time_ms=recovery_time_ms,
            additional_path_cost=additional_path_cost,
            final_outcome=final_outcome,
            details_json=_json(details),
        )
        db.add(event)
        db.commit()
        db.refresh(event)
        return event

    def recovery_events(self, db: Session, mission_id: str) -> list[models.MissionRecoveryEvent]:
        if not db.get(models.Mission, mission_id):
            raise DomainError(f"Mission {mission_id} was not found", 404)
        return list(
            db.scalars(
                select(models.MissionRecoveryEvent)
                .where(models.MissionRecoveryEvent.mission_id == mission_id)
                .order_by(models.MissionRecoveryEvent.created_at)
            ).all()
        )

    def plan_versions(self, db: Session, mission_id: str) -> list[models.PlanVersion]:
        if not db.get(models.Mission, mission_id):
            raise DomainError(f"Mission {mission_id} was not found", 404)
        return list(
            db.scalars(
                select(models.PlanVersion)
                .where(models.PlanVersion.mission_id == mission_id)
                .order_by(models.PlanVersion.version_number)
            ).all()
        )

    def snapshot(self, db: Session, warehouse_id: str) -> dict[str, Any]:
        warehouse = self.require_warehouse(db, warehouse_id)
        cells = db.scalars(
            select(models.GridCell).where(models.GridCell.warehouse_id == warehouse_id)
        ).all()
        robots = db.scalars(
            select(models.Robot).where(models.Robot.warehouse_id == warehouse_id)
        ).all()
        packages = db.scalars(
            select(models.Package).where(models.Package.warehouse_id == warehouse_id)
        ).all()
        stations = db.scalars(
            select(models.ChargingStation).where(models.ChargingStation.warehouse_id == warehouse_id)
        ).all()
        missions = db.scalars(
            select(models.Mission).where(
                models.Mission.warehouse_id == warehouse_id,
                models.Mission.status.not_in(["DELIVERED", "CANCELLED"]),
            )
        ).all()
        return {
            "warehouse": {
                "id": warehouse.id,
                "name": warehouse.name,
                "width": warehouse.width,
                "height": warehouse.height,
                "charge_target_percent": warehouse.charge_target_percent,
                "state_version": warehouse.state_version,
            },
            "cells": [
                {
                    "x": c.x,
                    "y": c.y,
                    "cell_type": c.cell_type,
                    "blocked": c.blocked,
                    "restricted": c.restricted,
                }
                for c in cells
            ],
            "robots": [
                {
                    "id": r.id,
                    "name": r.name,
                    "location": {"x": r.x, "y": r.y},
                    "battery_level": r.battery_level,
                    "energy_per_cell": r.energy_per_cell,
                    "carrying_capacity": r.carrying_capacity,
                    "max_payload_weight": r.max_payload_weight,
                    "current_load": r.current_load,
                    "status": r.status,
                    "current_mission_id": r.current_mission_id,
                    "execution_state": r.execution_state,
                    "current_path": _dict(r.current_path_json).get("path", [])
                    if r.current_path_json.startswith("{")
                    else json.loads(r.current_path_json),
                    "target_location": (
                        {"x": r.target_x, "y": r.target_y}
                        if r.target_x is not None and r.target_y is not None
                        else None
                    ),
                }
                for r in robots
            ],
            "packages": [
                {
                    "id": p.id,
                    "reference": p.reference,
                    "weight": p.weight,
                    "pickup_location": {"x": p.pickup_x, "y": p.pickup_y},
                    "destination": {"x": p.destination_x, "y": p.destination_y},
                    "status": p.status,
                }
                for p in packages
            ],
            "charging_stations": [
                {
                    "id": s.id,
                    "name": s.name,
                    "location": {"x": s.x, "y": s.y},
                    "status": s.status,
                    "available_slots": s.available_slots,
                }
                for s in stations
            ],
            "active_missions": [
                {
                    "id": m.id,
                    "package_id": m.package_id,
                    "status": m.status,
                    "destination": {"x": m.destination_x, "y": m.destination_y},
                    "assigned_robot_id": m.assigned_robot_id,
                }
                for m in missions
            ],
        }

    def event_history(self, db: Session, warehouse_id: str) -> tuple[list[models.DynamicEnvironmentEvent], list[models.MissionExecutionEvent]]:
        self.require_warehouse(db, warehouse_id)
        dynamic = db.scalars(
            select(models.DynamicEnvironmentEvent)
            .where(models.DynamicEnvironmentEvent.warehouse_id == warehouse_id)
            .order_by(desc(models.DynamicEnvironmentEvent.created_at))
        ).all()
        execution = db.scalars(
            select(models.MissionExecutionEvent)
            .join(models.Mission, models.Mission.id == models.MissionExecutionEvent.mission_id)
            .where(models.Mission.warehouse_id == warehouse_id)
            .order_by(desc(models.MissionExecutionEvent.event_at))
        ).all()
        return list(dynamic), list(execution)

    def delivery_tracking(self, db: Session, mission_id: str) -> list[models.DeliveryTracking]:
        if not db.get(models.Mission, mission_id):
            raise DomainError(f"Mission {mission_id} was not found", 404)
        return list(
            db.scalars(
                select(models.DeliveryTracking)
                .where(models.DeliveryTracking.mission_id == mission_id)
                .order_by(models.DeliveryTracking.occurred_at)
            ).all()
        )
