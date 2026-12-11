import json

from sqlalchemy import select

from app.config import get_settings
from app.db import Database
from app.models import Warehouse
from app.rag import WarehouseRAG
from app.schemas import (
    ChargingStationCreate,
    DynamicEventCreate,
    DynamicEventType,
    Location,
    PackageCreate,
    RobotCreate,
    WarehouseCreate,
)
from app.state import WarehouseStateManager


def seed_development_data() -> dict[str, str]:
    settings = get_settings()
    database = Database(settings.database_url)
    database.create_all()
    db = database.session_factory()
    state = WarehouseStateManager()
    try:
        warehouse = db.scalar(select(Warehouse).where(Warehouse.name == "Development Warehouse"))
        if not warehouse:
            warehouse = state.create_warehouse(
                db, WarehouseCreate(name="Development Warehouse", width=12, height=8)
            )
            state.create_robot(
                db,
                warehouse.id,
                RobotCreate(name="R-01", location=Location(x=0, y=0), carrying_capacity=2),
            )
            state.create_robot(
                db,
                warehouse.id,
                RobotCreate(name="R-02", location=Location(x=2, y=1), battery_level=82),
            )
            state.create_package(
                db,
                warehouse.id,
                PackageCreate(
                    reference="PKG-1001",
                    weight=2.5,
                    pickup_location=Location(x=1, y=1),
                    destination=Location(x=10, y=6),
                    sender_reference="sender-alpha",
                ),
            )
            state.create_package(
                db,
                warehouse.id,
                PackageCreate(
                    reference="PKG-1002",
                    weight=1.0,
                    pickup_location=Location(x=3, y=2),
                    destination=Location(x=8, y=5),
                    sender_reference="sender-beta",
                ),
            )
            state.create_charging_station(
                db,
                warehouse.id,
                ChargingStationCreate(name="CHG-A", location=Location(x=5, y=0), capacity=2),
            )
            state.record_dynamic_event(
                db,
                warehouse.id,
                DynamicEventCreate(
                    event_type=DynamicEventType.OBSTACLE_ADDED,
                    location=Location(x=6, y=3),
                    details={"reason": "development fixture"},
                    source="seed",
                ),
            )
        rag = WarehouseRAG(settings)
        rag.ensure_default_policies(db, warehouse.id)
        db.commit()
        return {"warehouse_id": warehouse.id, "database_url": settings.database_url}
    finally:
        db.close()


if __name__ == "__main__":
    print(json.dumps(seed_development_data(), indent=2))
