import random
from collections import deque

from sqlalchemy import select
from sqlalchemy.orm import Session

from app import models
from app.schemas import WarehouseCreate, WarehouseGenerateRequest
from app.state import WarehouseStateManager


Coordinate = tuple[int, int]


class WarehouseGenerator:
    """Reproducible procedural warehouse generator with connectivity preservation."""

    def __init__(self, state: WarehouseStateManager):
        self.state = state

    @staticmethod
    def _connected(width: int, height: int, blocked: set[Coordinate], points: list[Coordinate]) -> bool:
        if not points:
            return True
        start = points[0]
        if start in blocked:
            return False
        visited = {start}
        queue = deque([start])
        while queue:
            x, y = queue.popleft()
            for neighbor in ((x + 1, y), (x, y + 1), (x - 1, y), (x, y - 1)):
                if (
                    0 <= neighbor[0] < width
                    and 0 <= neighbor[1] < height
                    and neighbor not in blocked
                    and neighbor not in visited
                ):
                    visited.add(neighbor)
                    queue.append(neighbor)
        return all(point in visited for point in points)

    def generate(self, db: Session, payload: WarehouseGenerateRequest) -> models.Warehouse:
        rng = random.Random(payload.seed)
        all_cells = [(x, y) for x in range(payload.width) for y in range(payload.height)]
        required_count = payload.robot_count + payload.package_count * 2 + payload.charging_station_count
        if required_count >= len(all_cells):
            raise ValueError(
                "Warehouse dimensions are too small for the requested robots, packages, and charging stations"
            )
        warehouse = self.state.create_warehouse(
            db,
            WarehouseCreate(
                name=payload.name,
                width=payload.width,
                height=payload.height,
                charge_target_percent=payload.charge_target_percent,
            ),
        )
        reserved = rng.sample(all_cells, required_count)
        robot_points = reserved[: payload.robot_count]
        package_points = reserved[payload.robot_count : payload.robot_count + payload.package_count * 2]
        station_points = reserved[payload.robot_count + payload.package_count * 2 :]
        blocked: set[Coordinate] = set()
        shelf_candidates = [point for point in all_cells if point not in set(reserved)]
        rng.shuffle(shelf_candidates)
        target_shelves = int(payload.width * payload.height * payload.shelf_ratio)
        for candidate in shelf_candidates:
            if len(blocked) >= target_shelves:
                break
            trial = blocked | {candidate}
            if self._connected(payload.width, payload.height, trial, reserved):
                blocked = trial

        cells = db.scalars(
            select(models.GridCell).where(models.GridCell.warehouse_id == warehouse.id)
        ).all()
        cell_by_coordinate = {(cell.x, cell.y): cell for cell in cells}
        pickup_points = package_points[::2]
        destination_points = package_points[1::2]
        for coordinate, cell in cell_by_coordinate.items():
            if coordinate in blocked:
                cell.blocked = True
                cell.cell_type = "shelf"
            elif coordinate in station_points:
                cell.cell_type = "charging_station"
            elif coordinate in pickup_points:
                cell.cell_type = "pickup_station"
            elif coordinate in destination_points:
                cell.cell_type = "delivery_station"
            elif coordinate in robot_points:
                cell.cell_type = "robot_start"
            else:
                cell.cell_type = "storage_location" if rng.random() < 0.25 else "floor"

        for index, coordinate in enumerate(robot_points, start=1):
            db.add(
                models.Robot(
                    warehouse_id=warehouse.id,
                    name=f"R-{index:02d}",
                    x=coordinate[0],
                    y=coordinate[1],
                    battery_level=100.0,
                    movement_speed=1.0,
                    energy_model="linear",
                    energy_per_cell=1.0,
                    carrying_capacity=1,
                )
            )
        for index in range(payload.package_count):
            pickup = pickup_points[index]
            destination = destination_points[index]
            db.add(
                models.Package(
                    warehouse_id=warehouse.id,
                    reference=f"PKG-{payload.seed}-{index + 1:03d}",
                    weight=1.0 + (index % 4) * 0.5,
                    pickup_x=pickup[0],
                    pickup_y=pickup[1],
                    destination_x=destination[0],
                    destination_y=destination[1],
                    sender_reference=f"generator-{payload.seed}",
                )
            )
        for index, coordinate in enumerate(station_points, start=1):
            db.add(
                models.ChargingStation(
                    warehouse_id=warehouse.id,
                    name=f"CHG-{index:02d}",
                    x=coordinate[0],
                    y=coordinate[1],
                    capacity=1,
                    available_slots=1,
                    status="AVAILABLE",
                )
            )
        warehouse.state_version += 1
        db.commit()
        db.refresh(warehouse)
        return warehouse
