from datetime import datetime, timezone
from uuid import uuid4

from sqlalchemy import Boolean, DateTime, Float, ForeignKey, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.db import Base


def new_id() -> str:
    return str(uuid4())


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class Warehouse(Base):
    __tablename__ = "warehouses"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    width: Mapped[int] = mapped_column(Integer, nullable=False)
    height: Mapped[int] = mapped_column(Integer, nullable=False)
    charge_target_percent: Mapped[float] = mapped_column(Float, nullable=False, default=100.0)
    state_version: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class GridCell(Base):
    __tablename__ = "grid_cells"
    __table_args__ = (UniqueConstraint("warehouse_id", "x", "y", name="uq_grid_cell_coordinates"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    warehouse_id: Mapped[str] = mapped_column(ForeignKey("warehouses.id"), nullable=False, index=True)
    x: Mapped[int] = mapped_column(Integer, nullable=False)
    y: Mapped[int] = mapped_column(Integer, nullable=False)
    cell_type: Mapped[str] = mapped_column(String(40), nullable=False, default="floor")
    blocked: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    restricted: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    metadata_json: Mapped[str] = mapped_column(Text, nullable=False, default="{}")


class Robot(Base):
    __tablename__ = "robots"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    warehouse_id: Mapped[str] = mapped_column(ForeignKey("warehouses.id"), nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(80), nullable=False)
    x: Mapped[int] = mapped_column(Integer, nullable=False)
    y: Mapped[int] = mapped_column(Integer, nullable=False)
    initial_x: Mapped[int | None] = mapped_column(Integer, nullable=True)
    initial_y: Mapped[int | None] = mapped_column(Integer, nullable=True)
    battery_level: Mapped[float] = mapped_column(Float, nullable=False, default=100.0)
    movement_speed: Mapped[float] = mapped_column(Float, nullable=False, default=1.0)
    energy_model: Mapped[str] = mapped_column(String(120), nullable=False, default="linear")
    energy_per_cell: Mapped[float] = mapped_column(Float, nullable=False, default=1.0)
    carrying_capacity: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    max_payload_weight: Mapped[float | None] = mapped_column(Float, nullable=True, default=None)
    current_load: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    status: Mapped[str] = mapped_column(String(30), nullable=False, default="AVAILABLE")
    current_mission_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    execution_state: Mapped[str] = mapped_column(String(30), nullable=False, default="IDLE")
    current_path_json: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    target_x: Mapped[int | None] = mapped_column(Integer, nullable=True)
    target_y: Mapped[int | None] = mapped_column(Integer, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


class Package(Base):
    __tablename__ = "packages"
    __table_args__ = (UniqueConstraint("warehouse_id", "reference", name="uq_package_reference"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    warehouse_id: Mapped[str] = mapped_column(ForeignKey("warehouses.id"), nullable=False, index=True)
    reference: Mapped[str] = mapped_column(String(80), nullable=False)
    weight: Mapped[float] = mapped_column(Float, nullable=False)
    pickup_x: Mapped[int] = mapped_column(Integer, nullable=False)
    pickup_y: Mapped[int] = mapped_column(Integer, nullable=False)
    destination_x: Mapped[int] = mapped_column(Integer, nullable=False)
    destination_y: Mapped[int] = mapped_column(Integer, nullable=False)
    sender_reference: Mapped[str] = mapped_column(String(120), nullable=False)
    status: Mapped[str] = mapped_column(String(30), nullable=False, default="READY")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class Mission(Base):
    __tablename__ = "missions"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    warehouse_id: Mapped[str] = mapped_column(ForeignKey("warehouses.id"), nullable=False, index=True)
    package_id: Mapped[str] = mapped_column(ForeignKey("packages.id"), nullable=False, index=True)
    pickup_x: Mapped[int] = mapped_column(Integer, nullable=False)
    pickup_y: Mapped[int] = mapped_column(Integer, nullable=False)
    destination_x: Mapped[int] = mapped_column(Integer, nullable=False)
    destination_y: Mapped[int] = mapped_column(Integer, nullable=False)
    priority: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    sender_reference: Mapped[str] = mapped_column(String(120), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    assigned_robot_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    status: Mapped[str] = mapped_column(String(35), nullable=False, default="CREATED")
    execution_state: Mapped[str] = mapped_column(String(25), nullable=False, default="CREATED")
    current_plan_version_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    actual_state_json: Mapped[str] = mapped_column(Text, nullable=False, default="{}")


class RobotAssignment(Base):
    __tablename__ = "robot_assignments"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    mission_id: Mapped[str] = mapped_column(ForeignKey("missions.id"), nullable=False, index=True)
    robot_id: Mapped[str] = mapped_column(ForeignKey("robots.id"), nullable=False, index=True)
    assigned_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    unassigned_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    status: Mapped[str] = mapped_column(String(25), nullable=False, default="ACTIVE")


class ChargingStation(Base):
    __tablename__ = "charging_stations"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    warehouse_id: Mapped[str] = mapped_column(ForeignKey("warehouses.id"), nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(80), nullable=False)
    x: Mapped[int] = mapped_column(Integer, nullable=False)
    y: Mapped[int] = mapped_column(Integer, nullable=False)
    capacity: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    available_slots: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    status: Mapped[str] = mapped_column(String(25), nullable=False, default="AVAILABLE")


class DynamicEnvironmentEvent(Base):
    __tablename__ = "dynamic_environment_events"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    warehouse_id: Mapped[str] = mapped_column(ForeignKey("warehouses.id"), nullable=False, index=True)
    event_type: Mapped[str] = mapped_column(String(50), nullable=False)
    x: Mapped[int | None] = mapped_column(Integer, nullable=True)
    y: Mapped[int | None] = mapped_column(Integer, nullable=True)
    details_json: Mapped[str] = mapped_column(Text, nullable=False, default="{}")
    affected_cells_json: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    previous_state_json: Mapped[str] = mapped_column(Text, nullable=False, default="{}")
    new_state_json: Mapped[str] = mapped_column(Text, nullable=False, default="{}")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    state_version: Mapped[int] = mapped_column(Integer, nullable=False)
    source: Mapped[str] = mapped_column(String(30), nullable=False)


class MissionExecutionEvent(Base):
    __tablename__ = "mission_execution_events"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    mission_id: Mapped[str] = mapped_column(ForeignKey("missions.id"), nullable=False, index=True)
    robot_id: Mapped[str] = mapped_column(ForeignKey("robots.id"), nullable=False, index=True)
    event_type: Mapped[str] = mapped_column(String(40), nullable=False)
    event_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    evidence_json: Mapped[str] = mapped_column(Text, nullable=False, default="{}")
    source: Mapped[str] = mapped_column(String(30), nullable=False)
    simulator_confirmed: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    state_version: Mapped[int] = mapped_column(Integer, nullable=False)


class DeliveryTracking(Base):
    __tablename__ = "delivery_tracking"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    mission_id: Mapped[str] = mapped_column(ForeignKey("missions.id"), nullable=False, index=True)
    status: Mapped[str] = mapped_column(String(35), nullable=False)
    location_x: Mapped[int | None] = mapped_column(Integer, nullable=True)
    location_y: Mapped[int | None] = mapped_column(Integer, nullable=True)
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    execution_event_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    details_json: Mapped[str] = mapped_column(Text, nullable=False, default="{}")


class PlanVersion(Base):
    __tablename__ = "plan_versions"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    mission_id: Mapped[str] = mapped_column(ForeignKey("missions.id"), nullable=False, index=True)
    version_number: Mapped[int] = mapped_column(Integer, nullable=False)
    plan_json: Mapped[str] = mapped_column(Text, nullable=False)
    retrieved_rules_json: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    state_version: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    created_by: Mapped[str] = mapped_column(String(40), nullable=False, default="planner")


class MissionRecoveryEvent(Base):
    __tablename__ = "mission_recovery_events"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    mission_id: Mapped[str] = mapped_column(ForeignKey("missions.id"), nullable=False, index=True)
    trigger_event_id: Mapped[str | None] = mapped_column(String(36), nullable=True, index=True)
    old_environment_version: Mapped[int] = mapped_column(Integer, nullable=False)
    new_environment_version: Mapped[int] = mapped_column(Integer, nullable=False)
    original_route_json: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    new_route_json: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    violation_type: Mapped[str] = mapped_column(String(40), nullable=False)
    recovery_strategy: Mapped[str] = mapped_column(String(60), nullable=False)
    llm_invoked: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    revision_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    recovery_time_ms: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    additional_path_cost: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    final_outcome: Mapped[str] = mapped_column(String(40), nullable=False)
    details_json: Mapped[str] = mapped_column(Text, nullable=False, default="{}")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class KnowledgeDocument(Base):
    __tablename__ = "knowledge_documents"
    __table_args__ = (UniqueConstraint("warehouse_id", "document_key", name="uq_knowledge_document_key"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    warehouse_id: Mapped[str] = mapped_column(ForeignKey("warehouses.id"), nullable=False, index=True)
    document_key: Mapped[str] = mapped_column(String(120), nullable=False)
    doc_type: Mapped[str] = mapped_column(String(30), nullable=False)
    title: Mapped[str] = mapped_column(String(160), nullable=False)
    content: Mapped[str] = mapped_column(Text, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


class WarehousePolicy(Base):
    """Stable warehouse knowledge; rapidly changing state stays in warehouse tables."""

    __tablename__ = "warehouse_policies"
    __table_args__ = (UniqueConstraint("warehouse_id", "policy_key", name="uq_warehouse_policy_key"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    warehouse_id: Mapped[str] = mapped_column(ForeignKey("warehouses.id"), nullable=False, index=True)
    policy_key: Mapped[str] = mapped_column(String(120), nullable=False)
    title: Mapped[str] = mapped_column(String(160), nullable=False)
    category: Mapped[str] = mapped_column(String(50), nullable=False, index=True)
    content: Mapped[str] = mapped_column(Text, nullable=False)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    metadata_json: Mapped[str] = mapped_column(Text, nullable=False, default="{}")
    active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)
