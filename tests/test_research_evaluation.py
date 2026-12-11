from pathlib import Path

from app import models
from app.config import Settings
from app.evaluation.benchmark_data import build_command_cases
from app.evaluation.runner import (
    _run_planner_coroutine_without_loop,
    _run_simulator_trial,
    run_live_project_evaluation,
    run_mission_command_benchmark,
)
from app.main import create_app
from app.planning import MissionPlanningService
from app.rag import WarehouseRAG
from app.schemas import (
    AssignmentCreate,
    ChargingStationCreate,
    Location,
    MissionCreate,
    PackageCreate,
    PlanningRequest,
    RobotCreate,
    SimulationTickRequest,
    WarehouseCreate,
)
from app.state import WarehouseStateManager


def test_command_benchmark_is_labelled_and_mode_separated(tmp_path: Path):
    settings = Settings(planner_mode="test", rag_index_path=str(tmp_path / "unused.faiss"))
    planner = MissionPlanningService(settings, WarehouseStateManager(), WarehouseRAG(settings))
    cases = build_command_cases()
    assert 100 <= len(cases) <= 200
    result = run_mission_command_benchmark(planner, settings, cases, tmp_path)
    assert result["execution_modes"] == ["deterministic_test"]
    assert result["sample_count"] == len(cases)
    assert result["metrics"]["intent_schema_validity_rate"] == 1.0
    assert result["metrics"]["json_schema_validity_rate"] is None
    assert (tmp_path / "mission_command_raw.jsonl").exists()
    assert (tmp_path / "mission_command_raw.csv").exists()


def test_live_project_evaluation_uses_sqlite_project_state(tmp_path: Path):
    source_path = tmp_path / "project.db"
    source_url = f"sqlite:///{source_path.as_posix()}"
    source_settings = Settings(
        database_url=source_url,
        planner_mode="test",
        rag_index_path=str(tmp_path / "source-index"),
    )
    source_app = create_app(source_settings)
    source_services = source_app.state.services
    source_db = source_services.database.session_factory()
    try:
        warehouse = source_services.state.create_warehouse(
            source_db, WarehouseCreate(name="Original project warehouse", width=8, height=8)
        )
        source_services.state.create_robot(
            source_db,
            warehouse.id,
            RobotCreate(name="Original-R1", location=Location(x=0, y=0)),
        )
        source_services.state.create_charging_station(
            source_db,
            warehouse.id,
            ChargingStationCreate(name="Original-C1", location=Location(x=0, y=1)),
        )
        source_services.state.create_package(
            source_db,
            warehouse.id,
            PackageCreate(
                reference="ORIGINAL-1",
                pickup_location=Location(x=1, y=1),
                destination=Location(x=6, y=6),
            ),
        )
        warehouse_id = warehouse.id
    finally:
        source_db.close()
        source_services.database.engine.dispose()

    output = tmp_path / "live-results"
    result = run_live_project_evaluation(
        source_settings,
        source_url,
        output,
        warehouse_id=warehouse_id,
        max_packages=1,
        max_ticks=120,
    )
    assert result["execution_mode"] == "live_project_test_mode"
    assert result["source_state"]["robot_count"] == 1
    assert result["source_state"]["package_count"] == 1
    assert result["records"][0]["package_reference"] == "ORIGINAL-1"
    assert result["records"][0]["planning_status"] == "READY"
    assert result["records"][0]["validation_status"] == "VALID"
    assert result["records"][0]["delivered"] is True
    assert (output / "live_project_results.json").exists()
    assert (output / "live_project_raw.csv").exists()


def test_simulator_trial_records_actual_state_and_energy():
    result = _run_simulator_trial(
        seed=1701,
        width=8,
        height=8,
        shelf_ratio=0.05,
        robot_count=2,
        package_count=2,
        charging_station_count=1,
        battery_profile=[100, 70],
        station_availability="all_available",
        strategy="nearest_available",
        reservation_mode="time_reservation",
        dynamic_obstacle=False,
        impossible_mission=False,
        max_ticks=100,
    )
    assert result["execution_mode"] == "simulator_test_mode"
    assert result["success"] is True
    assert result["collision_count"] == 0
    assert result["energy_consumed"] == result["movement_count"]
    assert len(result["missions"]) == 2
    assert all(mission["status"] == "DELIVERED" for mission in result["missions"])


def test_configured_robot_payload_limit_is_validated_and_used_for_allocation():
    settings = Settings(database_url="sqlite://", planner_mode="test")
    services = create_app(settings).state.services
    db = services.database.session_factory()
    try:
        warehouse = services.state.create_warehouse(
            db, WarehouseCreate(name="Payload test", width=6, height=6)
        )
        robot = services.state.create_robot(
            db,
            warehouse.id,
            RobotCreate(
                name="R-payload",
                location=Location(x=0, y=0),
                max_payload_weight=1.0,
            ),
        )
        package = services.state.create_package(
            db,
            warehouse.id,
            PackageCreate(
                reference="HEAVY-1",
                weight=2.0,
                pickup_location=Location(x=1, y=1),
                destination=Location(x=4, y=4),
            ),
        )
        mission = services.state.create_mission(
            db, warehouse.id, MissionCreate(package_id=package.id)
        )
        services.state.assign_robot(db, mission.id, AssignmentCreate(robot_id=robot.id))
        planned = _run_planner_coroutine_without_loop(
            services.planner.plan(
                db,
                PlanningRequest(
                    warehouse_id=warehouse.id,
                    mission_id=mission.id,
                    instruction="Deliver package HEAVY-1 to (4, 4)",
                    use_rag=False,
                ),
            )
        )
        validation = services.constraints.validate_plan(
            db, warehouse.id, planned.plan, mission.id, robot.id
        )
        assert validation.status == "INVALID"
        assert any(item.constraint_type == "CAPACITY" for item in validation.violations)
    finally:
        db.close()
        services.database.engine.dispose()


def test_deadlock_fallback_yields_a_robot_to_an_unreserved_safe_cell(monkeypatch):
    import app.simulation as simulation_module

    settings = Settings(database_url="sqlite://", planner_mode="test")
    services = create_app(settings).state.services
    db = services.database.session_factory()
    try:
        warehouse = services.state.create_warehouse(
            db, WarehouseCreate(name="Deadlock yield test", width=6, height=6)
        )
        robot_ids = []
        mission_ids = []
        for index, (start, pickup, destination) in enumerate(
            [((1, 1), (4, 4), (5, 4)), ((3, 1), (0, 4), (0, 5))], start=1
        ):
            robot = services.state.create_robot(
                db,
                warehouse.id,
                RobotCreate(name=f"R-yield-{index}", location=Location(x=start[0], y=start[1])),
            )
            package = services.state.create_package(
                db,
                warehouse.id,
                PackageCreate(
                    reference=f"YIELD-{index}",
                    pickup_location=Location(x=pickup[0], y=pickup[1]),
                    destination=Location(x=destination[0], y=destination[1]),
                ),
            )
            mission = services.state.create_mission(
                db, warehouse.id, MissionCreate(package_id=package.id)
            )
            services.state.assign_robot(db, mission.id, AssignmentCreate(robot_id=robot.id))
            _run_planner_coroutine_without_loop(
                services.planner.plan(
                    db,
                    PlanningRequest(
                        warehouse_id=warehouse.id,
                        mission_id=mission.id,
                        instruction=f"Deliver package YIELD-{index} to ({destination[0]}, {destination[1]})",
                        use_rag=False,
                    ),
                )
            )
            robot_ids.append(robot.id)
            mission_ids.append(mission.id)

        monkeypatch.setattr(simulation_module, "time_expanded_a_star", lambda *_args, **_kwargs: None)
        tick = services.simulation.tick(
            db,
            SimulationTickRequest(
                warehouse_id=warehouse.id,
                mission_ids=mission_ids,
                reservation_mode="time_reservation",
            ),
        )
        assert tick.deadlock_detected is True
        assert tick.deadlock_resolved is True
        assert any("yielded one safe cell" in item.message for item in tick.results)
        locations = [
            (db.get(models.Robot, robot_id).x, db.get(models.Robot, robot_id).y)
            for robot_id in robot_ids
        ]
        assert len(locations) == len(set(locations))
    finally:
        db.close()
        services.database.engine.dispose()
