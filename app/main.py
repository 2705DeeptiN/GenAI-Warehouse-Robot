import json
from dataclasses import dataclass
from typing import Any

from fastapi import Depends, FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from sqlalchemy import desc, select
from sqlalchemy.orm import Session

from app import models
from app.config import Settings, get_settings
from app.db import Database
from app.planning import MissionPlanningService, PlanningError
from app.rag import RAGError, WarehouseRAG
from app.constraints import ConstraintEngine
from app.generator import WarehouseGenerator
from app.pathfinding import a_star, ranked_route_candidates
from app.recovery import MissionRecoveryService, RecoveryError
from app.simulation import WarehouseSimulation
from app.schemas import (
    AssignmentCreate,
    AssignmentRead,
    ChargingStationCreate,
    ChargingStationRead,
    ConstraintValidationResult,
    DeliveryTrackingRead,
    DynamicEventCreate,
    DynamicEventRead,
    EventHistoryRead,
    ExecutionEventCreate,
    ExecutionEventRead,
    GridCellCreate,
    GridCellRead,
    Location,
    MissionContextRead,
    MissionCreate,
    MissionRead,
    PathRequest,
    PathResponse,
    PackageCreate,
    PackageRead,
    Plan,
    PlanValidationRequest,
    PolicyCreate,
    PolicyRead,
    PolicyUpdate,
    PlanningRequest,
    PlanningResponse,
    PlanVersionRead,
    RetrievalRequest,
    RetrievalResponse,
    RetrievedDocument,
    RobotCreate,
    RobotRead,
    SimulationStatusRead,
    SimulationStepRequest,
    SimulationStepResponse,
    SimulationTickRequest,
    SimulationTickResponse,
    WarehouseResetResponse,
    RandomEventRequest,
    RecoveryEventRead,
    RecoveryRequest,
    RecoveryResponse,
    RouteCandidateRead,
    WarehouseCreate,
    WarehouseDeleteResponse,
    WarehouseGenerateRequest,
    WarehouseGenerateResponse,
    WarehouseRead,
    WarehouseStateRead,
)
from app.state import DomainError, WarehouseStateManager


@dataclass
class Services:
    settings: Settings
    database: Database
    state: WarehouseStateManager
    rag: WarehouseRAG
    planner: MissionPlanningService
    constraints: ConstraintEngine
    generator: WarehouseGenerator
    simulation: WarehouseSimulation
    recovery: MissionRecoveryService


def _warehouse_read(value: models.Warehouse) -> WarehouseRead:
    return WarehouseRead(
        id=value.id,
        name=value.name,
        width=value.width,
        height=value.height,
        charge_target_percent=value.charge_target_percent,
        state_version=value.state_version,
        created_at=value.created_at,
    )


def _grid_read(value: models.GridCell) -> GridCellRead:
    return GridCellRead(
        id=value.id,
        warehouse_id=value.warehouse_id,
        x=value.x,
        y=value.y,
        cell_type=value.cell_type,
        blocked=value.blocked,
        restricted=value.restricted,
        metadata=json.loads(value.metadata_json),
    )


def _robot_read(value: models.Robot) -> RobotRead:
    return RobotRead(
        id=value.id,
        warehouse_id=value.warehouse_id,
        name=value.name,
        location=Location(x=value.x, y=value.y),
        battery_level=value.battery_level,
        movement_speed=value.movement_speed,
        energy_model=value.energy_model,
        energy_per_cell=value.energy_per_cell,
        carrying_capacity=value.carrying_capacity,
        max_payload_weight=value.max_payload_weight,
        current_load=value.current_load,
        status=value.status,
        current_mission_id=value.current_mission_id,
        execution_state=value.execution_state,
        current_path=json.loads(value.current_path_json),
        target_location=(
            Location(x=value.target_x, y=value.target_y)
            if value.target_x is not None and value.target_y is not None
            else None
        ),
        updated_at=value.updated_at,
    )


def _package_read(value: models.Package) -> PackageRead:
    return PackageRead(
        id=value.id,
        warehouse_id=value.warehouse_id,
        reference=value.reference,
        weight=value.weight,
        pickup_location=Location(x=value.pickup_x, y=value.pickup_y),
        destination=Location(x=value.destination_x, y=value.destination_y),
        sender_reference=value.sender_reference,
        status=value.status,
        created_at=value.created_at,
    )


def _mission_read(value: models.Mission) -> MissionRead:
    return MissionRead(
        id=value.id,
        warehouse_id=value.warehouse_id,
        package_id=value.package_id,
        pickup_location=Location(x=value.pickup_x, y=value.pickup_y),
        destination=Location(x=value.destination_x, y=value.destination_y),
        priority=value.priority,
        sender_reference=value.sender_reference,
        created_at=value.created_at,
        assigned_robot_id=value.assigned_robot_id,
        status=value.status,
        execution_state=value.execution_state,
        current_plan_version_id=value.current_plan_version_id,
        actual_state=json.loads(value.actual_state_json),
    )


def _station_read(value: models.ChargingStation) -> ChargingStationRead:
    return ChargingStationRead(
        id=value.id,
        warehouse_id=value.warehouse_id,
        name=value.name,
        location=Location(x=value.x, y=value.y),
        capacity=value.capacity,
        available_slots=value.available_slots,
        status=value.status,
    )


def _dynamic_read(value: models.DynamicEnvironmentEvent) -> DynamicEventRead:
    location = Location(x=value.x, y=value.y) if value.x is not None and value.y is not None else None
    return DynamicEventRead(
        id=value.id,
        warehouse_id=value.warehouse_id,
        event_type=value.event_type,
        location=location,
        details=json.loads(value.details_json),
        affected_cells=[Location(x=item["x"], y=item["y"]) for item in json.loads(value.affected_cells_json)],
        previous_state=json.loads(value.previous_state_json),
        new_state=json.loads(value.new_state_json),
        created_at=value.created_at,
        state_version=value.state_version,
        source=value.source,
    )


def _execution_read(value: models.MissionExecutionEvent) -> ExecutionEventRead:
    return ExecutionEventRead(
        id=value.id,
        mission_id=value.mission_id,
        robot_id=value.robot_id,
        event_type=value.event_type,
        event_at=value.event_at,
        evidence=json.loads(value.evidence_json),
        source=value.source,
        simulator_confirmed=value.simulator_confirmed,
        state_version=value.state_version,
    )


def _tracking_read(value: models.DeliveryTracking) -> DeliveryTrackingRead:
    location = (
        Location(x=value.location_x, y=value.location_y)
        if value.location_x is not None and value.location_y is not None
        else None
    )
    return DeliveryTrackingRead(
        id=value.id,
        mission_id=value.mission_id,
        status=value.status,
        location=location,
        occurred_at=value.occurred_at,
        execution_event_id=value.execution_event_id,
        details=json.loads(value.details_json),
    )


def _plan_version_read(value: models.PlanVersion) -> PlanVersionRead:
    return PlanVersionRead(
        id=value.id,
        mission_id=value.mission_id,
        version_number=value.version_number,
        plan=json.loads(value.plan_json),
        retrieved_rules=[RetrievedDocument.model_validate(item) for item in json.loads(value.retrieved_rules_json)],
        state_version=value.state_version,
        created_at=value.created_at,
        created_by=value.created_by,
    )


def _policy_read(value: models.WarehousePolicy) -> PolicyRead:
    return PolicyRead(
        policy_id=value.id,
        warehouse_id=value.warehouse_id,
        policy_key=value.policy_key,
        title=value.title,
        category=value.category,
        content=value.content,
        version=value.version,
        metadata=json.loads(value.metadata_json),
        active=value.active,
        created_at=value.created_at,
        updated_at=value.updated_at,
    )


def _retrieval_read(warehouse_id: str, query: str, bundle: dict[str, Any]) -> RetrievalResponse:
    return RetrievalResponse(
        warehouse_id=warehouse_id,
        query=query,
        top_k=bundle["top_k"],
        status=bundle["status"],
        index_version=bundle["index_version"],
        candidates=[RetrievedDocument.model_validate(item) for item in bundle["candidates"]],
        results=[RetrievedDocument.model_validate(item) for item in bundle["results"]],
    )


def _route_candidate_read(candidate: Any) -> RouteCandidateRead:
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


def _recovery_read(value: models.MissionRecoveryEvent) -> RecoveryEventRead:
    return RecoveryEventRead(
        id=value.id,
        mission_id=value.mission_id,
        trigger_event_id=value.trigger_event_id,
        old_environment_version=value.old_environment_version,
        new_environment_version=value.new_environment_version,
        original_route=[Location(x=item["x"], y=item["y"]) for item in json.loads(value.original_route_json)],
        new_route=[Location(x=item["x"], y=item["y"]) for item in json.loads(value.new_route_json)],
        violation_type=value.violation_type,
        recovery_strategy=value.recovery_strategy,
        llm_invoked=value.llm_invoked,
        revision_count=value.revision_count,
        recovery_time_ms=value.recovery_time_ms,
        additional_path_cost=value.additional_path_cost,
        final_outcome=value.final_outcome,
        details=json.loads(value.details_json),
        created_at=value.created_at,
    )


def create_app(settings: Settings | None = None) -> FastAPI:
    resolved_settings = settings or get_settings()
    database = Database(resolved_settings.database_url)
    database.create_all()
    state = WarehouseStateManager()
    rag = WarehouseRAG(resolved_settings)
    planner = MissionPlanningService(resolved_settings, state, rag)
    constraints = ConstraintEngine(state)
    generator = WarehouseGenerator(state)
    recovery = MissionRecoveryService(resolved_settings, state, constraints, rag)
    simulation = WarehouseSimulation(state, constraints, recovery)
    services = Services(
        resolved_settings, database, state, rag, planner, constraints, generator,
        simulation, recovery,
    )

    app = FastAPI(
        title="Autonomous Warehouse Backend",
        version="0.1.0",
        description=(
            "Authoritative warehouse state, simulator-confirmed delivery tracking, and "
            "non-executing natural-language mission planning."
        ),
    )
    app.add_middleware(
        CORSMiddleware,
        allow_origins=[
            "http://localhost:5173",
            "http://127.0.0.1:5173",
            "http://localhost:4173",
            "http://127.0.0.1:4173",
        ],
        # Vite uses the next available port when 5173 is occupied. Keep the
        # development allowance limited to local browser origins while
        # accepting those port changes.
        allow_origin_regex=r"^https?://(localhost|127\.0\.0\.1)(:\d+)?$",
        allow_credentials=False,
        allow_methods=["*"],
        allow_headers=["*"],
    )
    app.state.services = services

    @app.exception_handler(DomainError)
    async def domain_error_handler(_request: Request, exc: DomainError):
        return JSONResponse(status_code=exc.status_code, content={"detail": exc.message})

    @app.exception_handler(PlanningError)
    async def planning_error_handler(_request: Request, exc: PlanningError):
        return JSONResponse(status_code=exc.status_code, content={"detail": exc.message})

    @app.exception_handler(RAGError)
    async def rag_error_handler(_request: Request, exc: RAGError):
        return JSONResponse(status_code=exc.status_code, content={"detail": exc.message})

    @app.exception_handler(RecoveryError)
    async def recovery_error_handler(_request: Request, exc: RecoveryError):
        return JSONResponse(status_code=exc.status_code, content={"detail": exc.message})

    def get_services(request: Request) -> Services:
        return request.app.state.services

    def get_db(services: Services = Depends(get_services)):
        db = services.database.session_factory()
        try:
            yield db
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()

    @app.get("/health")
    def health(services: Services = Depends(get_services)) -> dict[str, Any]:
        return {
            "status": "ok",
            "planner_mode": services.settings.planner_mode,
            "a_star_implemented": True,
            "plan_execution_enabled": False,
            "simulator_step_execution_enabled": True,
            "hierarchical_recovery_enabled": True,
            "llm_revision_enabled": services.settings.planner_mode == "real",
        }

    @app.post("/warehouses/generate", response_model=WarehouseGenerateResponse, status_code=201)
    def generate_warehouse(
        payload: WarehouseGenerateRequest,
        db: Session = Depends(get_db),
        services: Services = Depends(get_services),
    ):
        try:
            warehouse = services.generator.generate(db, payload)
        except ValueError as exc:
            raise DomainError(str(exc), 422) from exc
        return WarehouseGenerateResponse(
            warehouse=_warehouse_read(warehouse),
            seed=payload.seed,
            robot_count=payload.robot_count,
            package_count=payload.package_count,
            charging_station_count=payload.charging_station_count,
            charge_target_percent=payload.charge_target_percent,
        )

    @app.post("/warehouses", response_model=WarehouseRead, status_code=201)
    def create_warehouse(payload: WarehouseCreate, db: Session = Depends(get_db), services: Services = Depends(get_services)):
        return _warehouse_read(services.state.create_warehouse(db, payload))

    @app.get("/warehouses", response_model=list[WarehouseRead])
    def list_warehouses(db: Session = Depends(get_db)):
        return [_warehouse_read(item) for item in db.scalars(select(models.Warehouse).order_by(desc(models.Warehouse.created_at))).all()]

    @app.delete("/warehouses/{warehouse_id}", response_model=WarehouseDeleteResponse)
    def delete_warehouse(warehouse_id: str, db: Session = Depends(get_db), services: Services = Depends(get_services)):
        result = services.state.delete_warehouse(db, warehouse_id)
        try:
            services.rag.delete_warehouse_index(warehouse_id)
        except OSError:
            # SQLite records are authoritative; an unavailable cache file must not undo deletion.
            pass
        return result

    @app.get("/warehouses/{warehouse_id}/state", response_model=WarehouseStateRead)
    def warehouse_state(warehouse_id: str, db: Session = Depends(get_db), services: Services = Depends(get_services)):
        snapshot = services.state.snapshot(db, warehouse_id)
        warehouse = services.state.require_warehouse(db, warehouse_id)
        cells = db.scalars(select(models.GridCell).where(models.GridCell.warehouse_id == warehouse_id)).all()
        robots = db.scalars(select(models.Robot).where(models.Robot.warehouse_id == warehouse_id)).all()
        packages = db.scalars(select(models.Package).where(models.Package.warehouse_id == warehouse_id)).all()
        stations = db.scalars(select(models.ChargingStation).where(models.ChargingStation.warehouse_id == warehouse_id)).all()
        missions = db.scalars(select(models.Mission).where(models.Mission.warehouse_id == warehouse_id)).all()
        return WarehouseStateRead(
            warehouse=_warehouse_read(warehouse),
            cells=[_grid_read(cell) for cell in cells],
            robots=[_robot_read(robot) for robot in robots],
            packages=[_package_read(package) for package in packages],
            charging_stations=[_station_read(station) for station in stations],
            active_missions=[_mission_read(mission) for mission in missions if mission.status not in {"DELIVERED", "CANCELLED"}],
        )

    @app.post("/warehouses/{warehouse_id}/cells", response_model=GridCellRead, status_code=201)
    def create_cell(warehouse_id: str, payload: GridCellCreate, db: Session = Depends(get_db), services: Services = Depends(get_services)):
        return _grid_read(services.state.create_grid_cell(db, warehouse_id, payload))

    @app.post("/warehouses/{warehouse_id}/robots", response_model=RobotRead, status_code=201)
    def create_robot(warehouse_id: str, payload: RobotCreate, db: Session = Depends(get_db), services: Services = Depends(get_services)):
        return _robot_read(services.state.create_robot(db, warehouse_id, payload))

    @app.get("/warehouses/{warehouse_id}/robots", response_model=list[RobotRead])
    def list_robots(warehouse_id: str, db: Session = Depends(get_db), services: Services = Depends(get_services)):
        services.state.require_warehouse(db, warehouse_id)
        return [_robot_read(robot) for robot in db.scalars(select(models.Robot).where(models.Robot.warehouse_id == warehouse_id)).all()]

    @app.get("/robots/{robot_id}", response_model=RobotRead)
    def get_robot(robot_id: str, db: Session = Depends(get_db)):
        robot = db.get(models.Robot, robot_id)
        if not robot:
            raise DomainError(f"Robot {robot_id} was not found", 404)
        return _robot_read(robot)

    @app.post("/warehouses/{warehouse_id}/packages", response_model=PackageRead, status_code=201)
    def create_package(warehouse_id: str, payload: PackageCreate, db: Session = Depends(get_db), services: Services = Depends(get_services)):
        return _package_read(services.state.create_package(db, warehouse_id, payload))

    @app.get("/warehouses/{warehouse_id}/packages", response_model=list[PackageRead])
    def list_packages(warehouse_id: str, db: Session = Depends(get_db), services: Services = Depends(get_services)):
        services.state.require_warehouse(db, warehouse_id)
        return [_package_read(package) for package in db.scalars(select(models.Package).where(models.Package.warehouse_id == warehouse_id)).all()]

    @app.get("/packages/{package_id}", response_model=PackageRead)
    def get_package(package_id: str, db: Session = Depends(get_db)):
        package = db.get(models.Package, package_id)
        if not package:
            raise DomainError(f"Package {package_id} was not found", 404)
        return _package_read(package)

    @app.post("/warehouses/{warehouse_id}/charging-stations", response_model=ChargingStationRead, status_code=201)
    def create_station(warehouse_id: str, payload: ChargingStationCreate, db: Session = Depends(get_db), services: Services = Depends(get_services)):
        return _station_read(services.state.create_charging_station(db, warehouse_id, payload))

    @app.post("/warehouses/{warehouse_id}/dynamic-events", response_model=DynamicEventRead, status_code=201)
    def dynamic_event(warehouse_id: str, payload: DynamicEventCreate, db: Session = Depends(get_db), services: Services = Depends(get_services)):
        return _dynamic_read(services.state.record_dynamic_event(db, warehouse_id, payload))

    @app.post("/warehouses/{warehouse_id}/reset", response_model=WarehouseResetResponse)
    def reset_warehouse(warehouse_id: str, db: Session = Depends(get_db), services: Services = Depends(get_services)):
        return services.state.reset_warehouse(db, warehouse_id)

    @app.post("/warehouses/{warehouse_id}/policies", response_model=PolicyRead, status_code=201)
    def create_policy(
        warehouse_id: str,
        payload: PolicyCreate,
        db: Session = Depends(get_db),
        services: Services = Depends(get_services),
    ):
        return _policy_read(services.rag.create_policy(db, warehouse_id, payload))

    @app.get("/warehouses/{warehouse_id}/policies", response_model=list[PolicyRead])
    def list_policies(
        warehouse_id: str,
        db: Session = Depends(get_db),
        services: Services = Depends(get_services),
    ):
        return [_policy_read(item) for item in services.rag.list_policies(db, warehouse_id)]

    @app.get("/warehouses/{warehouse_id}/policies/{policy_id}", response_model=PolicyRead)
    def get_policy(
        warehouse_id: str,
        policy_id: str,
        db: Session = Depends(get_db),
        services: Services = Depends(get_services),
    ):
        return _policy_read(services.rag.get_policy(db, warehouse_id, policy_id))

    @app.put("/warehouses/{warehouse_id}/policies/{policy_id}", response_model=PolicyRead)
    def update_policy(
        warehouse_id: str,
        policy_id: str,
        payload: PolicyUpdate,
        db: Session = Depends(get_db),
        services: Services = Depends(get_services),
    ):
        return _policy_read(services.rag.update_policy(db, warehouse_id, policy_id, payload))

    @app.post("/warehouses/{warehouse_id}/retrieval", response_model=RetrievalResponse)
    def retrieve_warehouse_context(
        warehouse_id: str,
        payload: RetrievalRequest,
        db: Session = Depends(get_db),
        services: Services = Depends(get_services),
    ):
        snapshot = services.state.snapshot(db, warehouse_id)
        services.rag.refresh_live_state(db, warehouse_id, snapshot)
        bundle = services.rag.retrieve_with_status(
            db, warehouse_id, payload.query, payload.top_k
        )
        return _retrieval_read(warehouse_id, payload.query, bundle)

    @app.post("/warehouses/{warehouse_id}/retrieval/rebuild")
    def rebuild_warehouse_index(
        warehouse_id: str,
        db: Session = Depends(get_db),
        services: Services = Depends(get_services),
    ):
        snapshot = services.state.snapshot(db, warehouse_id)
        services.rag.refresh_live_state(db, warehouse_id, snapshot)
        return services.rag.rebuild_index(db, warehouse_id)

    @app.post("/path/calculate", response_model=PathResponse)
    def calculate_path(
        payload: PathRequest,
        db: Session = Depends(get_db),
        services: Services = Depends(get_services),
    ):
        snapshot = services.state.snapshot(db, payload.warehouse_id)
        robot = next((item for item in snapshot["robots"] if item["id"] == payload.robot_id), None)
        if not robot:
            raise DomainError(f"Robot {payload.robot_id} was not found", 404)
        start = payload.start or Location(**robot["location"])
        result = a_star(
            snapshot,
            (start.x, start.y),
            (payload.destination.x, payload.destination.y),
            payload.robot_id,
        )
        route_candidates = []
        if payload.allow_alternatives and result.status == "FOUND":
            route_candidates = [
                _route_candidate_read(candidate)
                for candidate in ranked_route_candidates(
                    snapshot,
                    (start.x, start.y),
                    (payload.destination.x, payload.destination.y),
                    payload.robot_id,
                    energy_per_cell=float(robot.get("energy_per_cell", 1.0)),
                )
            ]
            selected_candidate = next((item for item in route_candidates if item.selected), None)
            if selected_candidate:
                result.path = [(item.x, item.y) for item in selected_candidate.path]
                result.cost = selected_candidate.cost
                result.explored_nodes = selected_candidate.explored_nodes
        alternatives = [
            candidate.path
            for candidate in route_candidates
            if not candidate.selected
        ]
        selected_candidate = next((item for item in route_candidates if item.selected), None)
        return PathResponse(
            status=result.status,
            warehouse_id=payload.warehouse_id,
            robot_id=payload.robot_id,
            state_version=snapshot["warehouse"]["state_version"],
            path=[Location(x=x, y=y) for x, y in result.path],
            cost=result.cost,
            explored_nodes=result.explored_nodes,
            alternatives=alternatives,
            route_candidates=route_candidates,
            selected_route_label=selected_candidate.label if selected_candidate else None,
            selected_energy_cost=selected_candidate.energy_cost if selected_candidate else None,
            reason=result.reason,
        )

    @app.post("/constraints/validate", response_model=ConstraintValidationResult)
    def validate_constraints(
        payload: PlanValidationRequest,
        db: Session = Depends(get_db),
        services: Services = Depends(get_services),
    ):
        plan = payload.plan
        if payload.plan_version_id:
            plan_version = db.get(models.PlanVersion, payload.plan_version_id)
            if not plan_version:
                raise DomainError("Plan version was not found", 404)
            plan = Plan.model_validate(json.loads(plan_version.plan_json))
        if plan is None:
            raise DomainError("A plan or plan version is required", 422)
        return services.constraints.validate_plan(
            db,
            payload.warehouse_id,
            plan,
            payload.mission_id,
            payload.robot_id,
            payload.expected_state_version,
        )

    @app.post("/warehouses/{warehouse_id}/missions", response_model=MissionRead, status_code=201)
    def create_mission(warehouse_id: str, payload: MissionCreate, db: Session = Depends(get_db), services: Services = Depends(get_services)):
        return _mission_read(services.state.create_mission(db, warehouse_id, payload))

    @app.get("/warehouses/{warehouse_id}/missions", response_model=list[MissionRead])
    def list_missions(warehouse_id: str, db: Session = Depends(get_db), services: Services = Depends(get_services)):
        services.state.require_warehouse(db, warehouse_id)
        return [_mission_read(mission) for mission in db.scalars(select(models.Mission).where(models.Mission.warehouse_id == warehouse_id)).all()]

    @app.get("/missions/{mission_id}", response_model=MissionRead)
    def get_mission(mission_id: str, db: Session = Depends(get_db)):
        mission = db.get(models.Mission, mission_id)
        if not mission:
            raise DomainError(f"Mission {mission_id} was not found", 404)
        return _mission_read(mission)

    @app.get("/missions/{mission_id}/status")
    def mission_status(mission_id: str, db: Session = Depends(get_db)):
        mission = db.get(models.Mission, mission_id)
        if not mission:
            raise DomainError(f"Mission {mission_id} was not found", 404)
        warehouse = db.get(models.Warehouse, mission.warehouse_id)
        return {"mission_id": mission.id, "status": mission.status, "state_version": warehouse.state_version}

    @app.post("/missions/{mission_id}/assign", response_model=AssignmentRead, status_code=201)
    def assign_mission(mission_id: str, payload: AssignmentCreate, db: Session = Depends(get_db), services: Services = Depends(get_services)):
        return services.state.assign_robot(db, mission_id, payload)

    @app.post("/missions/{mission_id}/execution-events", response_model=ExecutionEventRead, status_code=201)
    def execution_event(mission_id: str, payload: ExecutionEventCreate, db: Session = Depends(get_db), services: Services = Depends(get_services)):
        return _execution_read(services.state.record_execution_event(db, mission_id, payload))

    @app.post("/missions/{mission_id}/recover", response_model=RecoveryResponse)
    async def recover_mission(
        mission_id: str,
        payload: RecoveryRequest,
        db: Session = Depends(get_db),
        services: Services = Depends(get_services),
    ):
        return await services.recovery.recover(db, mission_id, payload)

    @app.get("/missions/{mission_id}/recovery-events", response_model=list[RecoveryEventRead])
    def mission_recovery_events(
        mission_id: str,
        db: Session = Depends(get_db),
        services: Services = Depends(get_services),
    ):
        return [_recovery_read(item) for item in services.state.recovery_events(db, mission_id)]

    @app.get("/missions/{mission_id}/tracking", response_model=list[DeliveryTrackingRead])
    def mission_tracking(mission_id: str, db: Session = Depends(get_db), services: Services = Depends(get_services)):
        return [_tracking_read(item) for item in services.state.delivery_tracking(db, mission_id)]

    @app.get("/missions/{mission_id}/plan-versions", response_model=list[PlanVersionRead])
    def mission_plan_versions(mission_id: str, db: Session = Depends(get_db), services: Services = Depends(get_services)):
        return [_plan_version_read(item) for item in services.state.plan_versions(db, mission_id)]

    @app.get("/missions/{mission_id}/context", response_model=MissionContextRead)
    def mission_context(
        mission_id: str,
        db: Session = Depends(get_db),
        services: Services = Depends(get_services),
    ):
        mission = db.get(models.Mission, mission_id)
        if not mission:
            raise DomainError(f"Mission {mission_id} was not found", 404)
        live_state = services.state.snapshot(db, mission.warehouse_id)
        latest = db.scalar(
            select(models.PlanVersion)
            .where(models.PlanVersion.mission_id == mission_id)
            .order_by(desc(models.PlanVersion.version_number))
        )
        retrieved = []
        if latest:
            retrieved = [
                RetrievedDocument.model_validate(item)
                for item in json.loads(latest.retrieved_rules_json)
                if item.get("document_type") == "policy"
            ]
        return MissionContextRead(
            mission_id=mission_id,
            plan_version_id=latest.id if latest else None,
            state_version=live_state["warehouse"]["state_version"],
            retrieval_status="MATCHED" if retrieved else "NO_RELEVANT_RESULTS",
            retrieved_policies=retrieved,
            live_state=live_state,
        )

    @app.get("/warehouses/{warehouse_id}/events", response_model=EventHistoryRead)
    def event_history(warehouse_id: str, db: Session = Depends(get_db), services: Services = Depends(get_services)):
        dynamic, execution = services.state.event_history(db, warehouse_id)
        return EventHistoryRead(
            dynamic_events=[_dynamic_read(item) for item in dynamic],
            execution_events=[_execution_read(item) for item in execution],
        )

    @app.get("/warehouses/{warehouse_id}/simulation/status", response_model=SimulationStatusRead)
    def simulation_status(warehouse_id: str, db: Session = Depends(get_db), services: Services = Depends(get_services)):
        warehouse = services.state.require_warehouse(db, warehouse_id)
        return SimulationStatusRead(
            warehouse_id=warehouse_id,
            state_version=warehouse.state_version,
            path_planning_implemented=True,
        )

    @app.post("/simulation/step", response_model=SimulationStepResponse)
    def simulation_step(
        payload: SimulationStepRequest,
        db: Session = Depends(get_db),
        services: Services = Depends(get_services),
    ):
        return services.simulation.step(db, payload)

    @app.post("/simulation/tick", response_model=SimulationTickResponse)
    def simulation_tick(
        payload: SimulationTickRequest,
        db: Session = Depends(get_db),
        services: Services = Depends(get_services),
    ):
        return services.simulation.tick(db, payload)

    @app.post("/simulation/random-event", response_model=DynamicEventRead, status_code=201)
    def simulation_random_event(
        payload: RandomEventRequest,
        db: Session = Depends(get_db),
        services: Services = Depends(get_services),
    ):
        return _dynamic_read(services.simulation.random_event(db, payload))

    @app.post("/planning/mission", response_model=PlanningResponse)
    async def understand_and_plan(payload: PlanningRequest, db: Session = Depends(get_db), services: Services = Depends(get_services)):
        return await services.planner.plan(db, payload)

    return app


app = create_app()
