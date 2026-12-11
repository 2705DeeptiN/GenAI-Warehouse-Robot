from datetime import datetime
from enum import Enum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


class APIModel(BaseModel):
    model_config = ConfigDict(from_attributes=True)


class Location(APIModel):
    x: int = Field(ge=0)
    y: int = Field(ge=0)


class WarehouseCreate(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    width: int = Field(gt=0, le=500)
    height: int = Field(gt=0, le=500)
    charge_target_percent: float = Field(default=100.0, gt=0, le=100)


class WarehouseRead(WarehouseCreate):
    id: str
    state_version: int
    created_at: datetime


class WarehouseGenerateRequest(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    width: int = Field(gt=2, le=200)
    height: int = Field(gt=2, le=200)
    seed: int = Field(ge=0)
    shelf_ratio: float = Field(ge=0, le=0.45)
    robot_count: int = Field(ge=1, le=50)
    package_count: int = Field(ge=0, le=200)
    charging_station_count: int = Field(ge=1, le=20)
    charge_target_percent: float = Field(default=100.0, gt=0, le=100)


class WarehouseGenerateResponse(BaseModel):
    warehouse: WarehouseRead
    seed: int
    robot_count: int
    package_count: int
    charging_station_count: int
    charge_target_percent: float


class PolicyCreate(BaseModel):
    policy_id: str | None = Field(default=None, min_length=1, max_length=36)
    policy_key: str = Field(min_length=1, max_length=120)
    title: str = Field(min_length=1, max_length=160)
    category: str = Field(min_length=1, max_length=50)
    content: str = Field(min_length=1, max_length=20000)
    version: int = Field(default=1, ge=1)
    metadata: dict[str, Any] = Field(default_factory=dict)
    active: bool = True


class PolicyUpdate(BaseModel):
    title: str | None = Field(default=None, min_length=1, max_length=160)
    category: str | None = Field(default=None, min_length=1, max_length=50)
    content: str | None = Field(default=None, min_length=1, max_length=20000)
    version: int | None = Field(default=None, ge=1)
    metadata: dict[str, Any] | None = None
    active: bool | None = None


class PolicyRead(BaseModel):
    policy_id: str
    warehouse_id: str
    policy_key: str
    title: str
    category: str
    content: str
    version: int
    metadata: dict[str, Any]
    active: bool
    created_at: datetime
    updated_at: datetime


class GridCellCreate(BaseModel):
    x: int = Field(ge=0)
    y: int = Field(ge=0)
    cell_type: str = Field(default="floor", min_length=1, max_length=40)
    blocked: bool = False
    restricted: bool = False
    metadata: dict[str, Any] = Field(default_factory=dict)


class GridCellRead(GridCellCreate):
    id: str
    warehouse_id: str


class RobotStatus(str, Enum):
    AVAILABLE = "AVAILABLE"
    BUSY = "BUSY"
    CHARGING = "CHARGING"
    OFFLINE = "OFFLINE"
    FAULT = "FAULT"


class RobotCreate(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    location: Location
    battery_level: float = Field(default=100.0, ge=0, le=100)
    movement_speed: float = Field(default=1.0, gt=0)
    energy_model: str = Field(default="linear", min_length=1, max_length=120)
    energy_per_cell: float = Field(default=1.0, gt=0)
    carrying_capacity: int = Field(default=1, gt=0, le=100)
    max_payload_weight: float | None = Field(default=None, gt=0)


class RobotRead(APIModel):
    id: str
    warehouse_id: str
    name: str
    location: Location
    battery_level: float
    movement_speed: float
    energy_model: str
    energy_per_cell: float
    carrying_capacity: int
    max_payload_weight: float | None
    current_load: int
    status: RobotStatus
    current_mission_id: str | None
    execution_state: str
    current_path: list[Location]
    target_location: Location | None
    updated_at: datetime


class PackageStatus(str, Enum):
    READY = "READY"
    RESERVED = "RESERVED"
    PICKED_UP = "PICKED_UP"
    DELIVERED = "DELIVERED"


class PackageCreate(BaseModel):
    reference: str = Field(min_length=1, max_length=80)
    weight: float = Field(default=1.0, gt=0)
    pickup_location: Location
    destination: Location | None = None
    sender_reference: str = Field(default="operator", min_length=1, max_length=120)


class PackageRead(APIModel):
    id: str
    warehouse_id: str
    reference: str
    weight: float
    pickup_location: Location
    destination: Location
    sender_reference: str
    status: PackageStatus
    created_at: datetime


class MissionStatus(str, Enum):
    CREATED = "CREATED"
    ASSIGNED = "ASSIGNED"
    PICKUP_CONFIRMED = "PICKUP_CONFIRMED"
    IN_TRANSIT = "IN_TRANSIT"
    ARRIVED_DESTINATION = "ARRIVED_DESTINATION"
    DROPOFF_CONFIRMED = "DROPOFF_CONFIRMED"
    DELIVERED = "DELIVERED"
    CANCELLED = "CANCELLED"


class MissionExecutionState(str, Enum):
    CREATED = "CREATED"
    PLANNING = "PLANNING"
    VALIDATING = "VALIDATING"
    READY = "READY"
    EXECUTING = "EXECUTING"
    PAUSED = "PAUSED"
    REPLANNING = "REPLANNING"
    REVALIDATING = "REVALIDATING"
    RESUMED = "RESUMED"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"


class MissionCreate(BaseModel):
    package_id: str = Field(min_length=1)
    destination: Location | None = None
    priority: int = Field(default=0, ge=0, le=10)
    sender_reference: str | None = Field(default=None, max_length=120)


class MissionRead(APIModel):
    id: str
    warehouse_id: str
    package_id: str
    pickup_location: Location
    destination: Location
    priority: int
    sender_reference: str
    created_at: datetime
    assigned_robot_id: str | None
    status: MissionStatus
    execution_state: MissionExecutionState
    current_plan_version_id: str | None
    actual_state: dict[str, Any]


class AssignmentCreate(BaseModel):
    robot_id: str = Field(min_length=1)


class AssignmentRead(APIModel):
    id: str
    mission_id: str
    robot_id: str
    assigned_at: datetime
    unassigned_at: datetime | None
    status: str


class ChargingStationCreate(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    location: Location
    capacity: int = Field(default=1, gt=0, le=100)
    available_slots: int | None = Field(default=None, ge=0)
    status: str = Field(default="AVAILABLE", min_length=1, max_length=25)


class ChargingStationRead(APIModel):
    id: str
    warehouse_id: str
    name: str
    location: Location
    capacity: int
    available_slots: int
    status: str


class DynamicEventType(str, Enum):
    OBSTACLE_ADDED = "OBSTACLE_ADDED"
    OBSTACLE_REMOVED = "OBSTACLE_REMOVED"
    ROBOT_STATE_CHANGED = "ROBOT_STATE_CHANGED"
    CHARGING_STATION_CHANGED = "CHARGING_STATION_CHANGED"
    AISLE_BLOCKED = "AISLE_BLOCKED"
    AISLE_OPENED = "AISLE_OPENED"
    RESTRICTED_REGION_ADDED = "RESTRICTED_REGION_ADDED"
    RESTRICTED_REGION_REMOVED = "RESTRICTED_REGION_REMOVED"
    BATTERY_CHANGED = "BATTERY_CHANGED"
    URGENT_TASK_CREATED = "URGENT_TASK_CREATED"
    RANDOM_EVENT = "RANDOM_EVENT"
    WAREHOUSE_OPERATIONAL_CHANGE = "WAREHOUSE_OPERATIONAL_CHANGE"


class DynamicEventCreate(BaseModel):
    event_type: DynamicEventType
    location: Location | None = None
    locations: list[Location] = Field(default_factory=list)
    robot_id: str | None = None
    charging_station_id: str | None = None
    package_id: str | None = None
    details: dict[str, Any] = Field(default_factory=dict)
    source: str = Field(default="simulator", min_length=1, max_length=30)


class DynamicEventRead(APIModel):
    id: str
    warehouse_id: str
    event_type: DynamicEventType
    location: Location | None
    details: dict[str, Any]
    affected_cells: list[Location] = Field(default_factory=list)
    previous_state: dict[str, Any] = Field(default_factory=dict)
    new_state: dict[str, Any] = Field(default_factory=dict)
    created_at: datetime
    state_version: int
    source: str


class ExecutionEventType(str, Enum):
    PICKUP_SUCCESS = "PICKUP_SUCCESS"
    MOVE_PROGRESS = "MOVE_PROGRESS"
    ARRIVED_DESTINATION = "ARRIVED_DESTINATION"
    DROPOFF_SUCCESS = "DROPOFF_SUCCESS"
    CHARGE_STARTED = "CHARGE_STARTED"
    CHARGE_COMPLETED = "CHARGE_COMPLETED"
    WAITED = "WAITED"


class ExecutionEventCreate(BaseModel):
    robot_id: str = Field(min_length=1)
    event_type: ExecutionEventType
    location: Location | None = None
    evidence: dict[str, Any] = Field(default_factory=dict)
    source: Literal["simulator"] = "simulator"
    simulator_confirmed: bool = True


class ExecutionEventRead(APIModel):
    id: str
    mission_id: str
    robot_id: str
    event_type: ExecutionEventType
    event_at: datetime
    evidence: dict[str, Any]
    source: str
    simulator_confirmed: bool
    state_version: int


class DeliveryTrackingRead(APIModel):
    id: str
    mission_id: str
    status: str
    location: Location | None
    occurred_at: datetime
    execution_event_id: str | None
    details: dict[str, Any]


class ActionType(str, Enum):
    PICKUP = "PICKUP"
    MOVE = "MOVE"
    DROPOFF = "DROPOFF"
    CHARGE = "CHARGE"
    WAIT = "WAIT"


class PlanAction(BaseModel):
    action_type: ActionType
    location: Location | None = None
    package_id: str | None = None
    station_id: str | None = None
    wait_seconds: int | None = Field(default=None, gt=0, le=86400)
    reason: str | None = Field(default=None, max_length=300)

    @model_validator(mode="after")
    def validate_action_fields(self):
        if self.action_type in {ActionType.PICKUP, ActionType.DROPOFF} and not self.package_id:
            raise ValueError(f"{self.action_type.value} requires package_id")
        if self.action_type == ActionType.MOVE and not self.location:
            raise ValueError("MOVE requires location")
        if self.action_type == ActionType.CHARGE and not (self.station_id or self.location):
            raise ValueError("CHARGE requires station_id or location")
        if self.action_type == ActionType.WAIT and not self.wait_seconds:
            raise ValueError("WAIT requires wait_seconds")
        return self


class MissionIntent(BaseModel):
    package_id: str | None = None
    package_reference: str | None = None
    destination: Location | None = None
    robot_id: str | None = None
    priority: int | None = Field(default=None, ge=0, le=10)
    sender_reference: str | None = None
    constraints: list[str] = Field(default_factory=list)
    clarification_questions: list[str] = Field(default_factory=list)
    contradictions: list[str] = Field(default_factory=list)


class RetrievedDocument(BaseModel):
    document_id: str
    source_policy_id: str | None = None
    document_type: str
    category: str | None = None
    title: str
    content: str
    score: float
    version: int | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)


class RetrievalRequest(BaseModel):
    query: str = Field(min_length=1, max_length=4000)
    top_k: int | None = Field(default=None, ge=1, le=20)


class RetrievalResponse(BaseModel):
    warehouse_id: str
    query: str
    top_k: int
    status: Literal["MATCHED", "NO_RELEVANT_RESULTS", "NO_KNOWLEDGE"]
    index_version: int
    candidates: list[RetrievedDocument] = Field(default_factory=list)
    results: list[RetrievedDocument] = Field(default_factory=list)


class MissionContextRead(BaseModel):
    mission_id: str
    plan_version_id: str | None
    state_version: int
    retrieval_status: Literal["MATCHED", "NO_RELEVANT_RESULTS", "NO_KNOWLEDGE"]
    retrieved_policies: list[RetrievedDocument] = Field(default_factory=list)
    live_state: dict[str, Any]


class Plan(BaseModel):
    mission_id: str
    state_version: int
    robot_id: str | None = None
    actions: list[PlanAction] = Field(min_length=1)
    route_feasibility: Literal["UNVERIFIED", "VALID", "INVALID"] = "UNVERIFIED"
    execution_status: Literal["NOT_EXECUTED", "READY", "EXECUTING", "COMPLETED"] = "NOT_EXECUTED"
    notes: list[str] = Field(default_factory=list)


class PlanVersionRead(BaseModel):
    id: str
    mission_id: str
    version_number: int
    plan: Plan
    retrieved_rules: list[RetrievedDocument] = Field(default_factory=list)
    state_version: int
    created_at: datetime
    created_by: str


class PlanningRequest(BaseModel):
    warehouse_id: str = Field(min_length=1)
    instruction: str = Field(min_length=3, max_length=4000)
    # The operator selects live records in the UI. These fields keep entity
    # identity separate from the natural-language sentence being interpreted.
    package_id: str | None = Field(default=None, min_length=1)
    robot_id: str | None = Field(default=None, min_length=1)
    priority: int | None = Field(default=None, ge=0, le=10)
    mission_id: str | None = None
    use_rag: bool = True


class PlanningResponse(BaseModel):
    status: Literal["READY", "NEEDS_CLARIFICATION", "CONTRADICTION", "ERROR"]
    mission_id: str | None
    plan_version_id: str | None
    retrieval_status: Literal["MATCHED", "NO_RELEVANT_RESULTS", "NO_KNOWLEDGE"] = "MATCHED"
    extracted_intent: MissionIntent
    clarification_questions: list[str] = Field(default_factory=list)
    contradictions: list[str] = Field(default_factory=list)
    retrieved_rules: list[RetrievedDocument] = Field(default_factory=list)
    plan: Plan | None = None
    error: str | None = None


class WarehouseStateRead(BaseModel):
    warehouse: WarehouseRead
    cells: list[GridCellRead]
    robots: list[RobotRead]
    packages: list[PackageRead]
    charging_stations: list[ChargingStationRead]
    active_missions: list[MissionRead]


class SimulationStatusRead(BaseModel):
    warehouse_id: str
    state_version: int
    simulator_execution_enabled: bool = True
    planner_executes_actions: bool = False
    path_planning_implemented: bool = False


class EventHistoryRead(BaseModel):
    dynamic_events: list[DynamicEventRead]
    execution_events: list[ExecutionEventRead]


class PathRequest(BaseModel):
    warehouse_id: str = Field(min_length=1)
    robot_id: str = Field(min_length=1)
    destination: Location
    start: Location | None = None
    allow_alternatives: bool = True


class RouteCandidateRead(BaseModel):
    label: str
    path: list[Location] = Field(default_factory=list)
    cost: float = 0.0
    energy_cost: float = 0.0
    turns: int = 0
    clearance_score: float = 0.0
    risk_penalty: float = 0.0
    explored_nodes: int = 0
    total_score: float = 0.0
    selected: bool = False
    selection_reason: str = ""


class PathResponse(BaseModel):
    status: Literal["FOUND", "NO_PATH", "INVALID_START", "INVALID_DESTINATION"]
    warehouse_id: str
    robot_id: str
    state_version: int
    path: list[Location] = Field(default_factory=list)
    cost: float = 0.0
    explored_nodes: int = 0
    alternatives: list[list[Location]] = Field(default_factory=list)
    route_candidates: list[RouteCandidateRead] = Field(default_factory=list)
    selected_route_label: str | None = None
    selected_energy_cost: float | None = None
    reason: str | None = None


class ConstraintViolation(BaseModel):
    constraint_type: Literal[
        "ACTION_VALIDITY",
        "PATH_FEASIBILITY",
        "BATTERY",
        "PRIORITY",
        "SAFETY",
        "COLLISION",
        "CAPACITY",
        "STATE_VERSION",
    ]
    affected_action: int | None = None
    location: Location | None = None
    reason: str
    severity: Literal["ERROR", "WARNING"] = "ERROR"


class ConstraintValidationResult(BaseModel):
    status: Literal["VALID", "INVALID"]
    warehouse_id: str
    mission_id: str | None
    robot_id: str | None
    plan_state_version: int
    validated_state_version: int
    violations: list[ConstraintViolation] = Field(default_factory=list)
    paths: dict[str, list[Location]] = Field(default_factory=dict)
    metrics: dict[str, Any] = Field(default_factory=dict)


class PlanValidationRequest(BaseModel):
    warehouse_id: str = Field(min_length=1)
    mission_id: str | None = None
    robot_id: str | None = None
    plan_version_id: str | None = None
    plan: Plan | None = None
    expected_state_version: int | None = Field(default=None, ge=0)

    @model_validator(mode="after")
    def require_plan_source(self):
        if not self.plan_version_id and not self.plan:
            raise ValueError("plan_version_id or plan is required")
        return self


class SimulationStepRequest(BaseModel):
    warehouse_id: str = Field(min_length=1)
    mission_id: str = Field(min_length=1)
    robot_id: str = Field(min_length=1)
    plan_version_id: str | None = None


class SimulationStepResponse(BaseModel):
    status: Literal["MOVED", "WAITING", "EVENT_RECORDED", "PAUSED", "COMPLETED"]
    message: str
    warehouse_id: str
    mission_id: str
    robot_id: str
    state_version: int
    robot: RobotRead
    validation: ConstraintValidationResult | None = None
    path: list[Location] = Field(default_factory=list)
    route_candidates: list[RouteCandidateRead] = Field(default_factory=list)
    selected_route_label: str | None = None
    plan_version_id: str | None = None


class SimulationTickRequest(BaseModel):
    warehouse_id: str = Field(min_length=1)
    mission_ids: list[str] = Field(default_factory=list)
    reservation_mode: Literal["time_reservation", "sequential"] = "time_reservation"


class ReservationRead(BaseModel):
    time_step: int = Field(ge=0)
    location: Location
    robot_id: str
    kind: Literal["cell", "edge"]
    from_location: Location | None = None


class SimulationTickResponse(BaseModel):
    warehouse_id: str
    state_version: int
    results: list[SimulationStepResponse] = Field(default_factory=list)
    reservation_mode: Literal["time_reservation", "sequential"] = "time_reservation"
    reservations: list[ReservationRead] = Field(default_factory=list)
    reservation_conflict_detected: bool = False
    deadlock_detected: bool = False
    deadlock_resolved: bool = False


class WarehouseResetResponse(BaseModel):
    warehouse_id: str
    state_version: int
    robots_reset: int
    packages_reset: int
    missions_reset: int
    message: str


class WarehouseDeleteResponse(BaseModel):
    warehouse_id: str
    name: str
    message: str


class RandomEventRequest(BaseModel):
    warehouse_id: str = Field(min_length=1)
    seed: int = Field(ge=0)


class RecoveryRequest(BaseModel):
    trigger_event_id: str | None = None
    plan_version_id: str | None = None
    max_revision_attempts: int = Field(default=2, ge=0, le=3)
    use_rag: bool = True


class RecoveryEventRead(APIModel):
    id: str
    mission_id: str
    trigger_event_id: str | None
    old_environment_version: int
    new_environment_version: int
    original_route: list[Location] = Field(default_factory=list)
    new_route: list[Location] = Field(default_factory=list)
    violation_type: str
    recovery_strategy: str
    llm_invoked: bool
    revision_count: int
    recovery_time_ms: float
    additional_path_cost: float
    final_outcome: str
    details: dict[str, Any] = Field(default_factory=dict)
    created_at: datetime


class RecoveryResponse(BaseModel):
    status: Literal[
        "LOCAL_RECOVERED",
        "NO_CHANGE",
        "REVISED",
        "PAUSED",
        "INFEASIBLE",
        "RETRY_EXHAUSTED",
    ]
    message: str
    mission_id: str
    robot_id: str | None
    old_environment_version: int
    new_environment_version: int
    strategy: str
    llm_invoked: bool
    revision_count: int
    plan_version_id: str | None
    recovery_event_id: str | None
    original_route: list[Location] = Field(default_factory=list)
    new_route: list[Location] = Field(default_factory=list)
    route_candidates: list[RouteCandidateRead] = Field(default_factory=list)
    failure_explanations: list[dict[str, Any]] = Field(default_factory=list)
    recovery_options: list[dict[str, Any]] = Field(default_factory=list)
    violations: list[ConstraintViolation] = Field(default_factory=list)
    validation: ConstraintValidationResult | None = None
