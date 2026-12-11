"""Run labelled extraction, policy-retrieval, and simulator experiments.

Raw files are written before aggregates. Model execution mode is stored on every
row so deterministic parser results can never be mixed with GPT-4o results.
"""

from __future__ import annotations

import asyncio
import csv
import importlib.metadata
import json
import platform
import random
import sqlite3
import statistics
import time
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.engine import make_url

from app import models
from app.config import Settings
from app.constraints import ConstraintEngine
from app.db import Database
from app.evaluation.allocation import AllocationStrategy, choose_robot
from app.evaluation.statistics import count_outcomes, summarize
from app.main import create_app
from app.pathfinding import a_star
from app.rag import DEFAULT_POLICIES, RAGError, WarehouseRAG
from app.schemas import (
    AssignmentCreate,
    ActionType,
    ChargingStationCreate,
    DynamicEventCreate,
    DynamicEventType,
    Location,
    MissionCreate,
    PackageCreate,
    Plan,
    PlanAction,
    PlanningRequest,
    RobotCreate,
    SimulationTickRequest,
    WarehouseCreate,
    WarehouseGenerateRequest,
)


def utc_timestamp() -> str:
    return datetime.now(timezone.utc).isoformat()


def environment_metadata(settings: Settings) -> dict[str, Any]:
    packages = {}
    for name in ("fastapi", "pydantic", "sqlalchemy", "openai", "numpy", "faiss-cpu", "sentence-transformers"):
        try:
            packages[name] = importlib.metadata.version(name)
        except importlib.metadata.PackageNotFoundError:
            packages[name] = None
    return {
        "timestamp_utc": utc_timestamp(),
        "python_version": platform.python_version(),
        "platform": platform.platform(),
        "processor": platform.processor() or None,
        "planner_mode": settings.planner_mode,
        "configured_model": settings.openai_model,
        "embedding_model": settings.rag_model_name,
        "dependencies": packages,
    }


def read_jsonl(path: Path) -> list[dict[str, Any]]:
    with path.open("r", encoding="utf-8") as stream:
        return [json.loads(line) for line in stream if line.strip()]


def _sqlite_source_path(database_url: str) -> Path:
    """Resolve a file-backed SQLite URL without changing the source database."""
    url = make_url(database_url)
    if url.get_backend_name() != "sqlite" or not url.database or url.database == ":memory:":
        raise ValueError("live-project evaluation requires a file-backed sqlite DATABASE_URL")
    source = Path(url.database)
    if not source.is_absolute():
        source = Path.cwd() / source
    return source.resolve()


def _backup_sqlite_database(source: Path, destination: Path) -> None:
    """Take a consistent SQLite backup so evaluation never mutates the UI database."""
    if not source.exists():
        raise FileNotFoundError(f"Project database was not found: {source}")
    destination.parent.mkdir(parents=True, exist_ok=True)
    if destination.exists():
        destination.unlink()
    with sqlite3.connect(str(source)) as source_connection, sqlite3.connect(str(destination)) as destination_connection:
        source_connection.backup(destination_connection)


def _run_project_planner_coroutine(coroutine: Any, planner_mode: str) -> Any:
    if planner_mode == "test":
        return _run_planner_coroutine_without_loop(coroutine)
    return asyncio.run(coroutine)


def run_live_project_evaluation(
    settings: Settings,
    database_url: str,
    output_dir: Path,
    *,
    warehouse_id: str | None = None,
    max_packages: int = 20,
    max_ticks: int = 300,
) -> dict[str, Any]:
    """Evaluate the production services against a snapshot of the user's SQLite data.

    The source database is copied with SQLite's backup API. Missions and simulator
    events are executed only in the copy, while the input warehouse, robots,
    packages, obstacles, stations, policies, and state version come from the
    user's project database rather than the fixed benchmark fixtures.
    """
    output_dir.mkdir(parents=True, exist_ok=True)
    source_path = _sqlite_source_path(database_url)
    snapshot_path = output_dir / "project_database_snapshot.sqlite3"
    _backup_sqlite_database(source_path, snapshot_path)
    snapshot_url = f"sqlite:///{snapshot_path.as_posix()}"
    live_settings = settings.model_copy(
        update={
            "database_url": snapshot_url,
            "rag_index_path": str(output_dir / "live-project-rag-index"),
        }
    )
    app = create_app(live_settings)
    services = app.state.services
    db = services.database.session_factory()
    try:
        warehouses = db.scalars(select(models.Warehouse).order_by(models.Warehouse.created_at.desc())).all()
        if warehouse_id:
            warehouse = db.get(models.Warehouse, warehouse_id)
            if warehouse is None:
                raise ValueError(f"Warehouse {warehouse_id!r} was not found in {source_path}")
        elif warehouses:
            # Auto-selection follows the most recently changed warehouse state,
            # not merely creation order. This keeps a live UI evaluation on the
            # warehouse that the user has actually edited most recently.
            candidates = []
            for candidate in warehouses:
                ready_count = db.scalar(
                    select(models.Package.id)
                    .where(
                        models.Package.warehouse_id == candidate.id,
                        models.Package.status == "READY",
                    )
                    .limit(1)
                )
                if ready_count:
                    candidates.append(candidate)
            warehouse = max(
                candidates,
                key=lambda item: (int(item.state_version), item.created_at),
                default=warehouses[0],
            )
        else:
            raise ValueError(f"No warehouses were found in {source_path}")

        selected_warehouse_id = warehouse.id
        source_snapshot = services.state.snapshot(db, selected_warehouse_id)
        policy_count_before = len(
            db.scalars(
                select(models.WarehousePolicy).where(
                    models.WarehousePolicy.warehouse_id == selected_warehouse_id
                )
            ).all()
        )
        # This is the same production default-policy bootstrap used by the seeded
        # application. Existing project policies are preserved in the snapshot.
        services.rag.ensure_default_policies(db, selected_warehouse_id)
        policy_count_after = len(
            db.scalars(
                select(models.WarehousePolicy).where(
                    models.WarehousePolicy.warehouse_id == selected_warehouse_id
                )
            ).all()
        )
        packages = [
            item for item in source_snapshot["packages"] if item["status"] == "READY"
        ][: max(0, int(max_packages))]
        records: list[dict[str, Any]] = []

        for package in packages:
            snapshot = services.state.snapshot(db, selected_warehouse_id)
            package = next(item for item in snapshot["packages"] if item["id"] == package["id"])
            instruction = (
                f"Deliver package {package['reference']} to "
                f"({package['destination']['x']}, {package['destination']['y']})"
            )
            selected_robot_id, estimates = choose_robot(snapshot, package, "energy_aware")
            record: dict[str, Any] = {
                "input_source": "project_database_snapshot",
                "warehouse_id": selected_warehouse_id,
                "warehouse_name": snapshot["warehouse"]["name"],
                "state_version_before": snapshot["warehouse"]["state_version"],
                "package_id": package["id"],
                "package_reference": package["reference"],
                "package_weight": package["weight"],
                "pickup_location": package["pickup_location"],
                "authoritative_destination": package["destination"],
                "instruction": instruction,
                "allocation_strategy": "energy_aware",
                "selected_robot_id": selected_robot_id,
                "allocation_estimates": [item.__dict__ for item in estimates],
                "execution_mode": "live_project_real" if settings.planner_mode == "real" else "live_project_test_mode",
                "mission_id": None,
                "planning_status": None,
                "validation_status": None,
                "retrieval_status": None,
                "planning_latency_ms": None,
                "api_request_sent": False,
                "raw_model_output": None,
                "usage": None,
                "error": None,
                "ticks_executed": 0,
                "waiting_steps": 0,
                "reservation_conflict_ticks": 0,
                "deadlock_detections": 0,
                "deadlock_resolutions": 0,
                "collision_count": 0,
                "movement_count": 0,
                "energy_consumed": 0.0,
                "charging_events": 0,
                "final_mission_status": None,
                "delivered": False,
            }
            if selected_robot_id is None:
                record["planning_status"] = "NO_FEASIBLE_ROBOT"
                record["error"] = "No feasible available robot in the authoritative project state"
                records.append(record)
                continue

            try:
                mission = services.state.create_mission(
                    db,
                    selected_warehouse_id,
                    MissionCreate(
                        package_id=package["id"],
                        destination=Location(**package["destination"]),
                        priority=0,
                        sender_reference="live-project-evaluation",
                    ),
                )
                services.state.assign_robot(db, mission.id, AssignmentCreate(robot_id=selected_robot_id))
                record["mission_id"] = mission.id
                trace: dict[str, Any] = {}
                started = time.perf_counter()
                planned = _run_project_planner_coroutine(
                    services.planner.plan(
                        db,
                        PlanningRequest(
                            warehouse_id=selected_warehouse_id,
                            mission_id=mission.id,
                            instruction=instruction,
                            package_id=package["id"],
                            robot_id=selected_robot_id,
                            use_rag=True,
                        ),
                        trace=trace,
                    ),
                    settings.planner_mode,
                )
                record["planning_latency_ms"] = (time.perf_counter() - started) * 1000
                record["planning_status"] = planned.status
                record["retrieval_status"] = planned.retrieval_status
                record["extracted_intent"] = planned.extracted_intent.model_dump(mode="json")
                record["raw_model_output"] = trace.get("raw_model_output")
                record["usage"] = trace.get("usage")
                record["api_request_sent"] = bool(trace.get("api_call_started"))
                if planned.status != "READY" or planned.plan is None:
                    record["error"] = {
                        "type": "PlanningNotReady",
                        "message": "; ".join(planned.contradictions or planned.clarification_questions),
                    }
                    record["final_mission_status"] = db.get(models.Mission, mission.id).status
                    records.append(record)
                    continue

                validation = services.constraints.validate_plan(
                    db,
                    selected_warehouse_id,
                    planned.plan,
                    mission.id,
                    selected_robot_id,
                )
                record["validation_status"] = validation.status
                record["validation_violations"] = [item.model_dump(mode="json") for item in validation.violations]
                if validation.status != "VALID":
                    record["error"] = {
                        "type": "ConstraintValidationFailed",
                        "message": "; ".join(item.reason for item in validation.violations),
                    }
                    record["final_mission_status"] = db.get(models.Mission, mission.id).status
                    records.append(record)
                    continue

                for tick_index in range(1, max_ticks + 1):
                    current_mission = db.get(models.Mission, mission.id)
                    if current_mission is None or current_mission.status in {"DELIVERED", "CANCELLED"}:
                        break
                    response = services.simulation.tick(
                        db,
                        SimulationTickRequest(
                            warehouse_id=selected_warehouse_id,
                            mission_ids=[mission.id],
                            reservation_mode="time_reservation",
                        ),
                    )
                    record["ticks_executed"] = tick_index
                    record["waiting_steps"] += sum(item.status == "WAITING" for item in response.results)
                    record["reservation_conflict_ticks"] += int(response.reservation_conflict_detected)
                    record["deadlock_detections"] += int(response.deadlock_detected)
                    record["deadlock_resolutions"] += int(response.deadlock_resolved)
                    current = services.state.snapshot(db, selected_warehouse_id)
                    occupied = [
                        (item["location"]["x"], item["location"]["y"])
                        for item in current["robots"]
                    ]
                    record["collision_count"] += int(len(occupied) != len(set(occupied)))

                final_mission = db.get(models.Mission, mission.id)
                record["final_mission_status"] = final_mission.status if final_mission else None
                record["delivered"] = bool(final_mission and final_mission.status == "DELIVERED")
                events = db.scalars(
                    select(models.MissionExecutionEvent).where(
                        models.MissionExecutionEvent.mission_id == mission.id
                    )
                ).all()
                robot = db.get(models.Robot, selected_robot_id)
                record["movement_count"] = sum(event.event_type == "MOVE_PROGRESS" for event in events)
                record["charging_events"] = sum(
                    event.event_type in {"CHARGE_STARTED", "CHARGE_COMPLETED"} for event in events
                )
                record["energy_consumed"] = record["movement_count"] * float(robot.energy_per_cell if robot else 1.0)
            except Exception as exc:
                record["error"] = {"type": type(exc).__name__, "message": str(exc)}
                if record["mission_id"]:
                    mission_row = db.get(models.Mission, record["mission_id"])
                    record["final_mission_status"] = mission_row.status if mission_row else None
            records.append(record)

        latencies = [row["planning_latency_ms"] for row in records if row.get("planning_latency_ms") is not None]
        attempted = len(records)
        result = {
            "experiment": "live_project_data_evaluation",
            "timestamp_utc": utc_timestamp(),
            "execution_mode": "live_project_real" if settings.planner_mode == "real" else "live_project_test_mode",
            "source_database": str(source_path),
            "snapshot_database": str(snapshot_path),
            "warehouse_id": selected_warehouse_id,
            "warehouse_name": warehouse.name,
            "environment": environment_metadata(settings),
            "source_state": {
                "warehouse_count": len(warehouses),
                "warehouse_state_version": source_snapshot["warehouse"]["state_version"],
                "width": source_snapshot["warehouse"]["width"],
                "height": source_snapshot["warehouse"]["height"],
                "robot_count": len(source_snapshot["robots"]),
                "package_count": len(source_snapshot["packages"]),
                "ready_package_count": sum(item["status"] == "READY" for item in source_snapshot["packages"]),
                "charging_station_count": len(source_snapshot["charging_stations"]),
                "blocked_cell_count": sum(item["blocked"] for item in source_snapshot["cells"]),
                "restricted_cell_count": sum(item["restricted"] for item in source_snapshot["cells"]),
                "policy_count_before_default_bootstrap": policy_count_before,
                "policy_count_after_default_bootstrap": policy_count_after,
            },
            "metrics": {
                "sample_count": attempted,
                "plan_ready_rate": sum(row.get("planning_status") == "READY" for row in records) / attempted if attempted else None,
                "constraint_valid_rate": sum(row.get("validation_status") == "VALID" for row in records) / attempted if attempted else None,
                "mission_delivery_success_rate": count_outcomes(row.get("delivered", False) for row in records),
                "planning_failure_count": sum(row.get("planning_status") != "READY" for row in records),
                "execution_failure_count": sum(bool(row.get("error")) for row in records),
                "api_request_count": sum(bool(row.get("api_request_sent")) for row in records),
                "api_failure_count": sum(bool(row.get("api_request_sent") and row.get("error")) for row in records),
                "planning_latency_ms": summarize(latencies),
                "ticks": summarize(row["ticks_executed"] for row in records),
                "energy_consumed": summarize(row["energy_consumed"] for row in records),
                "waiting_steps": sum(row["waiting_steps"] for row in records),
                "reservation_conflict_ticks": sum(row["reservation_conflict_ticks"] for row in records),
                "collision_count": sum(row["collision_count"] for row in records),
                "deadlock_detections": sum(row["deadlock_detections"] for row in records),
                "deadlock_resolutions": sum(row["deadlock_resolutions"] for row in records),
            },
            "records": records,
        }
        _write_json(output_dir / "live_project_results.json", result)
        _write_jsonl(output_dir / "live_project_raw.jsonl", records)
        _write_records_csv(output_dir / "live_project_raw.csv", records)
        _write_live_project_report(output_dir / "live_project_report.md", result)
        _write_live_project_figure(output_dir, result)
        return result
    finally:
        db.close()
        services.database.engine.dispose()


def _live_command_evaluation(live_result: dict[str, Any], output_dir: Path) -> dict[str, Any]:
    """Summarize command grounding against authoritative live package state.

    Live project records contain one generated, valid delivery instruction per
    READY package.  The package reference, destination, and selected robot are
    therefore labels from the copied project state, not labels from the fixed
    command benchmark.  This is intentionally reported as a live grounding
    smoke evaluation rather than as general natural-language accuracy.
    """
    records: list[dict[str, Any]] = []
    for source in live_result.get("records", []):
        expected = {
            "package_reference": source.get("package_reference"),
            "destination": source.get("authoritative_destination"),
            "robot_id": source.get("selected_robot_id"),
        }
        actual = source.get("extracted_intent") or {}
        actual_destination = actual.get("destination")
        records.append(
            {
                "input_source": "project_database_snapshot",
                "package_reference": source.get("package_reference"),
                "instruction": source.get("instruction"),
                "expected": expected,
                "actual": actual,
                "package_reference_match": actual.get("package_reference") == expected["package_reference"],
                "destination_match": actual_destination == expected["destination"],
                "robot_match": actual.get("robot_id") == expected["robot_id"],
                "schema_valid": bool(actual),
                "planning_status": source.get("planning_status"),
                "validation_status": source.get("validation_status"),
                "delivered": bool(source.get("delivered")),
                "error": source.get("error"),
                "execution_mode": source.get("execution_mode"),
            }
        )
    total = len(records)
    metrics = {
        "sample_count": total,
        "label_source": "authoritative package reference, destination, and assignment from project snapshot",
        "schema_validity_rate": sum(item["schema_valid"] for item in records) / total if total else 0.0,
        "package_reference_grounding_rate": sum(item["package_reference_match"] for item in records) / total if total else 0.0,
        "destination_grounding_rate": sum(item["destination_match"] for item in records) / total if total else 0.0,
        "robot_grounding_rate": sum(item["robot_match"] for item in records) / total if total else 0.0,
        "plan_ready_rate": sum(item["planning_status"] == "READY" for item in records) / total if total else 0.0,
        "constraint_valid_rate": sum(item["validation_status"] == "VALID" for item in records) / total if total else 0.0,
        "delivery_success_rate": count_outcomes(item["delivered"] for item in records),
        "execution_failure_count": sum(item["error"] is not None for item in records),
    }
    result = {
        "experiment": "live_project_command_grounding",
        "timestamp_utc": utc_timestamp(),
        "execution_mode": live_result["execution_mode"],
        "source_database": live_result["source_database"],
        "snapshot_database": live_result["snapshot_database"],
        "warehouse_id": live_result["warehouse_id"],
        "warehouse_name": live_result["warehouse_name"],
        "source_state": live_result["source_state"],
        "metrics": metrics,
        "records": records,
    }
    output_dir.mkdir(parents=True, exist_ok=True)
    _write_json(output_dir / "live_command_results.json", result)
    _write_jsonl(output_dir / "live_command_raw.jsonl", records)
    _write_records_csv(output_dir / "live_command_raw.csv", records)
    _write_live_command_figure(output_dir, result)
    return result


def _live_simulator_evaluation(live_result: dict[str, Any], output_dir: Path) -> dict[str, Any]:
    """Write simulator-only metrics from missions executed on live state."""
    records = [
        {
            "input_source": "project_database_snapshot",
            "package_reference": item.get("package_reference"),
            "robot_id": item.get("selected_robot_id"),
            "planning_status": item.get("planning_status"),
            "validation_status": item.get("validation_status"),
            "final_mission_status": item.get("final_mission_status"),
            "delivered": bool(item.get("delivered")),
            "ticks": item.get("ticks_executed", 0),
            "energy_consumed": item.get("energy_consumed", 0.0),
            "waiting_steps": item.get("waiting_steps", 0),
            "reservation_conflict_ticks": item.get("reservation_conflict_ticks", 0),
            "collision_count": item.get("collision_count", 0),
            "deadlock_detections": item.get("deadlock_detections", 0),
            "deadlock_resolutions": item.get("deadlock_resolutions", 0),
            "charging_events": item.get("charging_events", 0),
            "error": item.get("error"),
            "execution_mode": item.get("execution_mode"),
        }
        for item in live_result.get("records", [])
    ]
    result = {
        "experiment": "live_project_simulator_metrics",
        "timestamp_utc": utc_timestamp(),
        "execution_mode": live_result["execution_mode"],
        "simulator_mode": "time_reservation",
        "source_database": live_result["source_database"],
        "snapshot_database": live_result["snapshot_database"],
        "warehouse_id": live_result["warehouse_id"],
        "warehouse_name": live_result["warehouse_name"],
        "source_state": live_result["source_state"],
        "metrics": {
            "sample_count": len(records),
            "delivery_success": count_outcomes(item["delivered"] for item in records),
            "ticks": summarize(item["ticks"] for item in records),
            "energy_consumed": summarize(item["energy_consumed"] for item in records),
            "waiting_steps": sum(item["waiting_steps"] for item in records),
            "reservation_conflict_ticks": sum(item["reservation_conflict_ticks"] for item in records),
            "collision_count": sum(item["collision_count"] for item in records),
            "deadlock_detections": sum(item["deadlock_detections"] for item in records),
            "deadlock_resolutions": sum(item["deadlock_resolutions"] for item in records),
            "charging_events": sum(item["charging_events"] for item in records),
        },
        "records": records,
    }
    output_dir.mkdir(parents=True, exist_ok=True)
    _write_json(output_dir / "live_simulator_results.json", result)
    _write_jsonl(output_dir / "live_simulator_raw.jsonl", records)
    _write_records_csv(output_dir / "live_simulator_raw.csv", records)
    _write_live_simulator_figure(output_dir, result)
    return result


def run_live_rag_evaluation(
    settings: Settings,
    snapshot_database: str | Path,
    live_result: dict[str, Any],
    output_dir: Path,
) -> dict[str, Any]:
    """Run the existing RAG ablation against the live project policy corpus.

    The policy documents come from the project snapshot.  The query labels still
    come from the independently authored policy-query benchmark, so the report
    explicitly records both sources and must not be described as UI-generated
    query accuracy.
    """
    output_dir.mkdir(parents=True, exist_ok=True)
    snapshot_path = Path(snapshot_database).resolve()
    snapshot_url = f"sqlite:///{snapshot_path.as_posix()}"
    rag_settings = settings.model_copy(
        update={
            "database_url": snapshot_url,
            "rag_index_path": str(output_dir / "live-rag-index"),
        }
    )
    app = create_app(rag_settings)
    services = app.state.services
    db = services.database.session_factory()
    try:
        result = run_rag_benchmark(
            rag_settings,
            db,
            live_result["warehouse_id"],
            output_dir,
        )
    finally:
        db.close()
        services.database.engine.dispose()
    result.update(
        {
            "experiment": "live_project_rag_ablation",
            "input_source": "project_database_snapshot",
            "source_database": live_result["source_database"],
            "snapshot_database": live_result["snapshot_database"],
            "warehouse_id": live_result["warehouse_id"],
            "warehouse_name": live_result["warehouse_name"],
            "source_state": live_result["source_state"],
            "query_source": "evaluation/data/policy_queries.json",
            "policy_source": "warehouse policies from the project database snapshot",
        }
    )
    # Replace the generic benchmark filename with the same provenance-rich
    # result so opening either JSON file cannot silently lose the live source.
    _write_json(output_dir / "rag_results.json", result)
    _write_json(output_dir / "live_rag_results.json", result)
    return result


def run_live_evaluation_bundle(
    settings: Settings,
    database_url: str,
    output_dir: Path,
    *,
    warehouse_id: str | None = None,
    max_packages: int = 20,
    max_ticks: int = 300,
) -> dict[str, Any]:
    """Run all live-data tracks from one immutable project snapshot.

    The end-to-end live project run is performed once.  Command-grounding and
    simulator reports are derived from its raw records, while the RAG ablation
    uses the same SQLite snapshot and the live warehouse policy corpus.
    """
    output_dir.mkdir(parents=True, exist_ok=True)
    project_dir = output_dir / "live-project"
    command_dir = output_dir / "live-command"
    rag_dir = output_dir / "live-rag"
    simulator_dir = output_dir / "live-simulator"
    live_result = run_live_project_evaluation(
        settings,
        database_url,
        project_dir,
        warehouse_id=warehouse_id,
        max_packages=max_packages,
        max_ticks=max_ticks,
    )
    command_result = _live_command_evaluation(live_result, command_dir)
    simulator_result = _live_simulator_evaluation(live_result, simulator_dir)
    rag_result = run_live_rag_evaluation(
        settings,
        live_result["snapshot_database"],
        live_result,
        rag_dir,
    )
    manifest = {
        "experiment": "live_project_evaluation_bundle",
        "timestamp_utc": utc_timestamp(),
        "execution_mode": live_result["execution_mode"],
        "source_database": live_result["source_database"],
        "snapshot_database": live_result["snapshot_database"],
        "warehouse_id": live_result["warehouse_id"],
        "warehouse_name": live_result["warehouse_name"],
        "source_state": live_result["source_state"],
        "tracks": {
            "live_project": "live-project/live_project_results.json",
            "live_command": "live-command/live_command_results.json",
            "live_rag": "live-rag/live_rag_results.json",
            "live_simulator": "live-simulator/live_simulator_results.json",
        },
        "limitations": [
            "Live command grounding uses authoritative package labels from the project state and is not a 130-case natural-language benchmark.",
            "Live RAG uses live warehouse policies with the independently authored policy-query labels; it is not a set of UI-generated query labels.",
            "Live simulator metrics are the actual time-reservation missions from the live project packages; generated multi-scenario ablations remain under the fixed simulator study.",
        ],
        "metrics": {
            "live_project": live_result["metrics"],
            "live_command": command_result["metrics"],
            "live_rag": rag_result["summaries"],
            "live_simulator": simulator_result["metrics"],
        },
    }
    _write_json(output_dir / "live_evaluation_manifest.json", manifest)
    _write_live_bundle_report(output_dir / "live_evaluation_report.md", manifest)
    return {
        "manifest": manifest,
        "live_project": live_result,
        "live_command": command_result,
        "live_rag": rag_result,
        "live_simulator": simulator_result,
    }


def _create_command_fixture(state: Any, db: Any, case: dict[str, Any]) -> str:
    """Persist a benchmark case as real authoritative SQLite warehouse state."""
    warehouse = state.create_warehouse(
        db,
        WarehouseCreate(name=f"Benchmark {case['case_id']}", width=10, height=10),
    )
    fixture = case["fixture"]
    robot_location = (0, 0)
    battery = 100.0
    if fixture.startswith("low_battery_"):
        battery = 1.0
    state.create_robot(
        db,
        warehouse.id,
        RobotCreate(
            name="R-01",
            location=Location(x=robot_location[0], y=robot_location[1]),
            battery_level=battery,
        ),
    )
    robot_two = state.create_robot(
        db,
        warehouse.id,
        RobotCreate(name="R-02", location=Location(x=0, y=9)),
    )
    if fixture.startswith("low_battery_"):
        robot_two.status = "OFFLINE"
        db.commit()
    state.create_package(
        db,
        warehouse.id,
        PackageCreate(
            reference="BOX-001",
            weight=1.0,
            pickup_location=Location(x=1, y=1),
            destination=Location(x=8, y=8),
        ),
    )
    state.create_package(
        db,
        warehouse.id,
        PackageCreate(
            reference="BOX-002",
            weight=1.5,
            pickup_location=Location(x=1, y=8),
            destination=Location(x=8, y=1),
        ),
    )
    if fixture == "blocked_destination":
        state.record_dynamic_event(
            db,
            warehouse.id,
            DynamicEventCreate(
                event_type=DynamicEventType.OBSTACLE_ADDED,
                location=Location(x=5, y=5),
                source="evaluation",
            ),
        )
    elif fixture == "separated_map":
        state.record_dynamic_event(
            db,
            warehouse.id,
            DynamicEventCreate(
                event_type=DynamicEventType.OBSTACLE_ADDED,
                locations=[Location(x=4, y=y) for y in range(10)],
                source="evaluation",
            ),
        )
    elif fixture == "low_battery_charger":
        state.create_charging_station(
            db,
            warehouse.id,
            ChargingStationCreate(name="CHG-1", location=Location(x=0, y=1)),
        )
    return warehouse.id


def _constraint_engine_decision(
    *,
    planner: Any,
    constraints: ConstraintEngine,
    db: Any,
    warehouse_id: str,
    intent: Any,
) -> tuple[str, list[str]]:
    """Validate an extracted intent through the production state and constraint code."""
    if intent is None:
        return "ERROR", ["No validated intent was returned"]
    if intent.contradictions:
        return "REJECT", list(intent.contradictions)
    if intent.clarification_questions or not intent.destination:
        return "CLARIFY", list(intent.clarification_questions)
    snapshot = planner.state.snapshot(db, warehouse_id)
    package = None
    if intent.package_id:
        package = next((item for item in snapshot["packages"] if item["id"] == intent.package_id), None)
    if package is None and intent.package_reference:
        package = next(
            (
                item
                for item in snapshot["packages"]
                if item["reference"].casefold() == intent.package_reference.casefold()
            ),
            None,
        )
    if package is None:
        return "REJECT", ["Package reference does not resolve to authoritative state"]
    if intent.robot_id:
        robot = next((item for item in snapshot["robots"] if item["id"] == intent.robot_id), None)
        if robot is None:
            return "REJECT", ["Robot id does not resolve to authoritative state"]
    else:
        robot = next(
            (item for item in snapshot["robots"] if item["status"] == "AVAILABLE"),
            None,
        )
    if robot is None or robot["status"] != "AVAILABLE":
        return "REJECT", ["No available robot can be selected from authoritative state"]
    try:
        mission = planner.state.create_mission(
            db,
            warehouse_id,
            MissionCreate(
                package_id=package["id"],
                destination=intent.destination,
                priority=int(intent.priority or 0),
                sender_reference="command-benchmark",
            ),
        )
        planner.state.assign_robot(db, mission.id, AssignmentCreate(robot_id=robot["id"]))
    except Exception as exc:
        from app.state import DomainError

        if isinstance(exc, DomainError):
            return "REJECT", [exc.message]
        raise

    current = planner.state.snapshot(db, warehouse_id)
    current_robot = next(item for item in current["robots"] if item["id"] == robot["id"])
    route_to_pickup = a_star(
        current,
        (current_robot["location"]["x"], current_robot["location"]["y"]),
        (package["pickup_location"]["x"], package["pickup_location"]["y"]),
        robot["id"],
    )
    route_to_destination = a_star(
        current,
        (package["pickup_location"]["x"], package["pickup_location"]["y"]),
        (intent.destination.x, intent.destination.y),
        robot["id"],
    )
    actions = []
    required_energy = (
        (route_to_pickup.cost + route_to_destination.cost) * float(current_robot["energy_per_cell"])
        if route_to_pickup.status == "FOUND" and route_to_destination.status == "FOUND"
        else float("inf")
    )
    if float(current_robot["battery_level"]) <= 10.0 or required_energy > float(current_robot["battery_level"]):
        station = planner._nearest_reachable_station(current, current_robot)
        if station:
            actions.append(
                PlanAction(
                    action_type=ActionType.CHARGE,
                    station_id=station["id"],
                    location=Location(**station["location"]),
                    reason="Reachable charging stop supplied by authoritative benchmark fixture",
                )
            )
    actions.extend(
        [
            PlanAction(
                action_type=ActionType.PICKUP,
                location=Location(**package["pickup_location"]),
                package_id=package["id"],
            ),
            PlanAction(action_type=ActionType.MOVE, location=intent.destination),
            PlanAction(
                action_type=ActionType.DROPOFF,
                location=intent.destination,
                package_id=package["id"],
            ),
        ]
    )
    fresh = planner.state.snapshot(db, warehouse_id)
    plan = Plan(
        mission_id=mission.id,
        state_version=fresh["warehouse"]["state_version"],
        robot_id=robot["id"],
        actions=actions,
    )
    validation = constraints.validate_plan(
        db,
        warehouse_id,
        plan,
        mission.id,
        robot["id"],
        expected_state_version=fresh["warehouse"]["state_version"],
    )
    return (
        "ACCEPT" if validation.status == "VALID" else "REJECT",
        [item.reason for item in validation.violations],
    )


def _intent_class(intent: Any) -> str:
    if intent.contradictions:
        return "CONTRADICTION"
    if intent.clarification_questions:
        return "CLARIFICATION"
    if not intent.destination or not (intent.package_id or intent.package_reference):
        return "CLARIFICATION"
    return "COMPLETE"


def _entity_slot(intent: Any, slot: str) -> Any:
    if slot == "package_reference":
        return intent.package_reference
    if slot == "destination":
        return intent.destination.model_dump(mode="json") if intent.destination else None
    if slot == "robot_id":
        return intent.robot_id
    if slot == "priority":
        return intent.priority
    raise KeyError(slot)


def _run_planner_coroutine_without_loop(coroutine):
    """Run deterministic service coroutines that contain no asynchronous I/O."""
    try:
        coroutine.send(None)
    except StopIteration as result:
        return result.value
    coroutine.close()
    raise RuntimeError("The deterministic evaluator unexpectedly yielded asynchronous work")


def run_mission_command_benchmark(
    planner: Any,
    settings: Settings,
    cases: list[dict[str, Any]],
    output_dir: Path,
) -> dict[str, Any]:
    output_dir.mkdir(parents=True, exist_ok=True)
    database = Database("sqlite://")
    database.create_all()
    db = database.session_factory()
    constraints = ConstraintEngine(planner.state)
    records = []
    for case in cases:
        warehouse_id = _create_command_fixture(planner.state, db, case)
        snapshot = planner.state.snapshot(db, warehouse_id)
        trace: dict[str, Any] = {}
        started = time.perf_counter()
        actual = None
        error = None
        try:
            if settings.planner_mode == "test":
                actual = planner._test_understanding(case["instruction"], snapshot)
                trace.update(
                    execution_mode="deterministic_test",
                    model=None,
                    actual_output=actual.model_dump(mode="json"),
                    schema_valid=True,
                )
            else:
                actual = asyncio.run(
                    planner.understand(
                        case["instruction"], snapshot, [], "NO_KNOWLEDGE", trace=trace
                    )
                )
        except Exception as exc:  # Every failed call is retained as a raw row.
            error = {"type": type(exc).__name__, "message": str(exc)}
            trace.setdefault("error", str(exc))
        elapsed = (time.perf_counter() - started) * 1000
        actual_class = _intent_class(actual) if actual is not None else "ERROR"
        if actual is not None:
            downstream_status, downstream_reasons = _constraint_engine_decision(
                planner=planner,
                constraints=constraints,
                db=db,
                warehouse_id=warehouse_id,
                intent=actual,
            )
            actual_output = actual.model_dump(mode="json")
        else:
            downstream_status, downstream_reasons, actual_output = "ERROR", [], None
        expected = case["expected"]
        slot_matches = {}
        if actual is not None:
            for slot in ("package_reference", "destination", "robot_id", "priority"):
                slot_matches[slot] = _entity_slot(actual, slot) == expected.get(slot)
        records.append(
            {
                "case_id": case["case_id"],
                "category": case["category"],
                "instruction": case["instruction"],
                "fixture": case["fixture"],
                "input_context": snapshot,
                "execution_mode": trace.get("execution_mode", settings.planner_mode),
                "model": trace.get("response_model", trace.get("model")),
                "timestamp_utc": utc_timestamp(),
                "execution_latency_ms": trace.get("latency_ms", elapsed),
                "api_latency_ms": trace.get("latency_ms", elapsed) if trace.get("execution_mode") == "real" else None,
                "processing_latency_ms": trace.get("latency_ms", elapsed) if trace.get("execution_mode") != "real" else None,
                "expected": expected,
                "actual": actual_output,
                "actual_intent_class": actual_class,
                "expected_decision": expected["decision"],
                "actual_downstream_decision": downstream_status,
                "downstream_reasons": downstream_reasons,
                "slot_matches": slot_matches,
                "schema_valid": trace.get("schema_valid", actual is not None),
                "error": error or trace.get("error"),
                "raw_model_output": trace.get("raw_model_output"),
                "request_payload": trace.get("request_payload"),
                "usage": trace.get("usage"),
            }
        )

    grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for record in records:
        grouped[record["category"]].append(record)
    categories = {}
    for category, group in sorted(grouped.items()):
        categories[category] = _benchmark_metrics(group)
    summary = _benchmark_metrics(records)
    modes = sorted({record["execution_mode"] for record in records})
    result = {
        "experiment": "mission_command_benchmark",
        "timestamp_utc": utc_timestamp(),
        "execution_modes": modes,
        "model": settings.openai_model if "real" in modes else None,
        "sample_count": len(records),
        "environment": environment_metadata(settings),
        "metrics": summary,
        "per_category": categories,
        "records": records,
    }
    _write_json(output_dir / "mission_command_results.json", result)
    _write_jsonl(output_dir / "mission_command_raw.jsonl", records)
    _write_records_csv(output_dir / "mission_command_raw.csv", records)
    _write_command_figure(output_dir, result)
    db.close()
    database.engine.dispose()
    return result


def _benchmark_metrics(records: list[dict[str, Any]]) -> dict[str, Any]:
    total = len(records)
    schema_count = sum(bool(row["schema_valid"]) for row in records)
    real_records = [row for row in records if row["execution_mode"] == "real"]
    intent_accuracy = sum(
        row["actual_intent_class"] == row["expected"]["intent_class"] for row in records
    )
    downstream_accuracy = sum(
        row["actual_downstream_decision"] == row["expected_decision"] for row in records
    )
    expected_rejections = [row for row in records if row["expected_decision"] == "REJECT"]
    expected_clarifications = [row for row in records if row["expected_decision"] == "CLARIFY"]
    expected_acceptances = [row for row in records if row["expected_decision"] == "ACCEPT"]
    false_accept = sum(row["actual_downstream_decision"] == "ACCEPT" for row in expected_rejections)
    false_reject = sum(row["actual_downstream_decision"] == "REJECT" for row in expected_acceptances)
    true_reject = sum(row["actual_downstream_decision"] == "REJECT" for row in expected_rejections)
    correct_clarification = sum(
        row["actual_downstream_decision"] == "CLARIFY" for row in expected_clarifications
    )
    slots = ("package_reference", "destination", "robot_id", "priority")
    slot_metrics = {
        slot: {
            "sample_count": sum(slot in row["slot_matches"] for row in records),
            "accuracy": (
                sum(bool(row["slot_matches"].get(slot)) for row in records)
                / max(1, sum(slot in row["slot_matches"] for row in records))
            ),
        }
        for slot in slots
    }
    execution_latencies = [
        float(row["execution_latency_ms"])
        for row in records
        if row["execution_latency_ms"] is not None
    ]
    api_latencies = [float(row["api_latency_ms"]) for row in records if row["api_latency_ms"] is not None]
    return {
        "sample_count": total,
        "intent_classification_accuracy": intent_accuracy / total if total else 0.0,
        "entity_grounding": slot_metrics,
        "intent_schema_validity_rate": schema_count / total if total else 0.0,
        "json_schema_validity_rate": (
            sum(bool(row["schema_valid"]) for row in real_records) / len(real_records)
            if real_records
            else None
        ),
        "correct_rejection_rate": true_reject / len(expected_rejections) if expected_rejections else None,
        "correct_clarification_rate": correct_clarification / len(expected_clarifications) if expected_clarifications else None,
        "false_accept_count": false_accept,
        "false_accept_rate": false_accept / len(expected_rejections) if expected_rejections else None,
        "false_reject_count": false_reject,
        "false_reject_rate": false_reject / len(expected_acceptances) if expected_acceptances else None,
        "downstream_validation_accuracy": downstream_accuracy / total if total else 0.0,
        "execution_failure_count": sum(row["error"] is not None for row in records),
        "api_request_count": len(real_records),
        "api_failure_count": (
            sum(row["error"] is not None for row in real_records) if real_records else None
        ),
        "execution_latency_ms": summarize(execution_latencies),
        "api_latency_ms": summarize(api_latencies),
    }


def run_rag_benchmark(
    settings: Settings,
    db: Any,
    warehouse_id: str,
    output_dir: Path,
    *,
    top_ks: tuple[int, ...] = (1, 3, 5),
    thresholds: tuple[float, ...] = (0.0, 0.12, 0.25),
) -> dict[str, Any]:
    """Evaluate retrieved policy IDs against a separately authored query key."""
    from app.models import Warehouse

    warehouse = db.get(Warehouse, warehouse_id)
    if warehouse is None:
        raise ValueError(f"Warehouse not found: {warehouse_id}")
    query_path = Path(__file__).resolve().parents[2] / "evaluation" / "data" / "policy_queries.json"
    queries = json.loads(query_path.read_text(encoding="utf-8"))
    raw_records = []
    policy_keys_by_id = {
        policy.id: policy.policy_key
        for policy in db.query(models.WarehousePolicy).filter_by(warehouse_id=warehouse_id).all()
    }
    for item in queries:
        expected = set(item["expected_policy_keys"])
        raw_records.append(
            {
                "query_id": item["query_id"],
                "query": item["query"],
                "expected_policy_keys": sorted(expected),
                "top_k": 0,
                "similarity_threshold": None,
                "execution_mode": "no_rag_baseline",
                "status": "DISABLED",
                "candidates": [],
                "results": [],
                "retrieved_policy_keys": [],
                "precision": 1.0 if not expected else 0.0,
                "recall": 1.0 if not expected else 0.0,
                "reciprocal_rank": 0.0,
                "no_relevant_result_correct": not expected,
                "retrieval_latency_ms": 0.0,
                "error": None,
            }
        )
    availability_error = None
    for top_k in top_ks:
        for threshold in thresholds:
            configured = settings.model_copy(update={"rag_top_k": top_k, "rag_min_score": threshold})
            rag = WarehouseRAG(configured)
            for item in queries:
                started = time.perf_counter()
                try:
                    bundle = rag.retrieve_with_status(db, warehouse_id, item["query"], top_k)
                    error = None
                    records = bundle["results"]
                    retrieved_keys = [
                        policy_keys_by_id[result["source_policy_id"]]
                        for result in records
                        if result.get("source_policy_id") in policy_keys_by_id
                    ]
                except RAGError as exc:
                    bundle = {"status": "UNAVAILABLE", "candidates": [], "results": []}
                    error = exc.message
                    records = []
                    retrieved_keys = []
                    availability_error = availability_error or exc.message
                elapsed_ms = (time.perf_counter() - started) * 1000
                expected = set(item["expected_policy_keys"])
                actual = set(retrieved_keys)
                raw_records.append(
                    {
                        "query_id": item["query_id"],
                        "query": item["query"],
                        "expected_policy_keys": sorted(expected),
                        "top_k": top_k,
                        "similarity_threshold": threshold,
                        "execution_mode": "real_rag" if settings.planner_mode == "real" else "deterministic_test_mode",
                        "status": bundle["status"],
                        "candidates": bundle.get("candidates", []),
                        "results": records,
                        "retrieved_policy_keys": retrieved_keys,
                        "precision": len(actual & expected) / len(actual) if actual else (1.0 if not expected else 0.0),
                        "recall": len(actual & expected) / len(expected) if expected else None,
                        "reciprocal_rank": next(
                            (1.0 / (index + 1) for index, key in enumerate(retrieved_keys) if key in expected),
                            0.0 if expected else None,
                        ),
                        "no_relevant_result_correct": (not actual) if not expected else None,
                        "retrieval_latency_ms": elapsed_ms,
                        "error": error,
                    }
                )
    config_groups = defaultdict(list)
    for row in raw_records:
        config_groups[(row["top_k"], row["similarity_threshold"])].append(row)
    summaries = []
    for (top_k, threshold), group in sorted(config_groups.items()):
        relevant = [row for row in group if row["expected_policy_keys"]]
        precisions = [row["precision"] for row in relevant]
        recalls = [row["recall"] for row in relevant if row["recall"] is not None]
        reciprocal_ranks = [row["reciprocal_rank"] for row in relevant if row["reciprocal_rank"] is not None]
        precision_mean = statistics.fmean(precisions) if precisions else None
        recall_mean = statistics.fmean(recalls) if recalls else None
        f1 = (
            2 * precision_mean * recall_mean / (precision_mean + recall_mean)
            if precision_mean is not None and recall_mean is not None and precision_mean + recall_mean
            else 0.0 if precision_mean == 0 or recall_mean == 0 else None
        )
        summaries.append(
            {
                "top_k": top_k,
                "similarity_threshold": threshold,
                "query_count": len(group),
                "precision": precision_mean,
                "recall": recall_mean,
                "f1": f1,
                "mean_reciprocal_rank": statistics.fmean(reciprocal_ranks) if reciprocal_ranks else None,
                "no_relevant_result_correct_count": sum(bool(row["no_relevant_result_correct"]) for row in group),
                "retrieval_latency_ms": summarize(row["retrieval_latency_ms"] for row in group),
            }
        )
    result = {
        "experiment": "warehouse_rag_benchmark",
        "timestamp_utc": utc_timestamp(),
        "execution_mode": "real_rag" if settings.planner_mode == "real" else "deterministic_test_mode",
        "embedding_model": settings.rag_model_name,
        "error": availability_error,
        "environment": environment_metadata(settings),
        "expected_documents": [item["policy_key"] for item in DEFAULT_POLICIES],
        "summaries": summaries,
        "records": raw_records,
    }
    output_dir.mkdir(parents=True, exist_ok=True)
    _write_json(output_dir / "rag_results.json", result)
    _write_jsonl(output_dir / "rag_raw.jsonl", raw_records)
    _write_records_csv(output_dir / "rag_raw.csv", raw_records)
    _write_rag_figure(output_dir, result)
    return result


def _run_simulator_trial(
    *,
    seed: int,
    width: int,
    height: int,
    shelf_ratio: float,
    robot_count: int,
    package_count: int,
    charging_station_count: int,
    battery_profile: list[float],
    station_availability: str,
    strategy: AllocationStrategy,
    reservation_mode: str,
    dynamic_obstacle: bool,
    impossible_mission: bool,
    max_ticks: int,
) -> dict[str, Any]:
    """Run one generated warehouse scenario through planner and simulator services."""
    settings = Settings(
        database_url="sqlite://",
        planner_mode="test",
        rag_index_path="data/evaluation-unused.faiss",
    )
    app = create_app(settings)
    services = app.state.services
    db = services.database.session_factory()
    try:
        generated = services.generator.generate(
            db,
            WarehouseGenerateRequest(
                name=f"Evaluation seed {seed}",
                width=width,
                height=height,
                seed=seed,
                shelf_ratio=shelf_ratio,
                robot_count=robot_count,
                package_count=package_count,
                charging_station_count=charging_station_count,
            ),
        )
        robot_rows = db.query(models.Robot).filter_by(warehouse_id=generated.id).order_by(models.Robot.name).all()
        station_rows = (
            db.query(models.ChargingStation)
            .filter_by(warehouse_id=generated.id)
            .order_by(models.ChargingStation.name)
            .all()
        )
        if station_availability == "disable_one" and station_rows:
            station = station_rows[0]
            services.state.record_dynamic_event(
                db,
                generated.id,
                DynamicEventCreate(
                    event_type=DynamicEventType.CHARGING_STATION_CHANGED,
                    charging_station_id=station.id,
                    details={"status": "DISABLED", "available_slots": 0, "generated_by": "evaluation", "seed": seed},
                    source="procedural",
                ),
            )
        rng = random.Random(seed + 7919)
        applied_batteries = []
        for index, robot in enumerate(robot_rows):
            level = battery_profile[index] if index < len(battery_profile) else rng.choice([35, 55, 75, 95])
            services.state.record_dynamic_event(
                db,
                generated.id,
                DynamicEventCreate(
                    event_type=DynamicEventType.BATTERY_CHANGED,
                    robot_id=robot.id,
                    details={"battery_level": float(level), "generated_by": "evaluation", "seed": seed},
                    source="procedural",
                ),
            )
            applied_batteries.append({"robot_id": robot.id, "battery_level": float(level)})

        snapshot = services.state.snapshot(db, generated.id)
        package_rows = list(snapshot["packages"][:package_count])
        if not package_rows:
            return {
                "seed": seed,
                "strategy": strategy,
                "reservation_mode": reservation_mode,
                "status": "NO_PACKAGES",
                "success": False,
            }

        if impossible_mission:
            package_to_block = package_rows[0]
            destination = package_to_block["destination"]
            services.state.record_dynamic_event(
                db,
                generated.id,
                DynamicEventCreate(
                    event_type=DynamicEventType.OBSTACLE_ADDED,
                    location=Location(x=destination["x"], y=destination["y"]),
                    details={"generated_by": "evaluation_impossible_case", "seed": seed},
                    source="procedural",
                ),
            )
            snapshot = services.state.snapshot(db, generated.id)

        allocation_records = []
        mission_ids = []
        planning_statuses = []
        mission_attempts = []
        for package in package_rows:
            snapshot = services.state.snapshot(db, generated.id)
            package = next(item for item in snapshot["packages"] if item["id"] == package["id"])
            selected_robot_id, estimates = choose_robot(snapshot, package, strategy)
            allocation_records.append(
                {
                    "package_id": package["id"],
                    "package_reference": package["reference"],
                    "selected_robot_id": selected_robot_id,
                    "estimates": [item.__dict__ for item in estimates],
                }
            )
            if selected_robot_id is None:
                planning_statuses.append("NO_FEASIBLE_ROBOT")
                mission_attempts.append(
                    {
                        "package_id": package["id"],
                        "mission_id": None,
                        "status": "FAILED_NO_FEASIBLE_ROBOT",
                    }
                )
                continue
            mission = services.state.create_mission(
                db,
                generated.id,
                MissionCreate(
                    package_id=package["id"],
                    destination=Location(**package["destination"]),
                    priority=0,
                    sender_reference=f"evaluation-seed-{seed}",
                ),
            )
            services.state.assign_robot(db, mission.id, AssignmentCreate(robot_id=selected_robot_id))
            planned = _run_planner_coroutine_without_loop(
                services.planner.plan(
                    db,
                    PlanningRequest(
                        warehouse_id=generated.id,
                        mission_id=mission.id,
                        instruction=(
                            f"Deliver package {package['reference']} to "
                            f"({package['destination']['x']}, {package['destination']['y']})"
                        ),
                        use_rag=False,
                    ),
                )
            )
            planning_statuses.append(planned.status)
            attempt = {
                "package_id": package["id"],
                "mission_id": mission.id,
                "status": f"FAILED_PLANNING_{planned.status}",
            }
            if planned.status == "READY":
                validation = services.constraints.validate_plan(
                    db,
                    generated.id,
                    planned.plan,
                    mission.id,
                    selected_robot_id,
                )
                planning_statuses[-1] = f"{planned.status}:{validation.status}"
                if validation.status == "VALID":
                    mission_ids.append(mission.id)
                    attempt["status"] = "PENDING"
                else:
                    attempt["status"] = "FAILED_VALIDATION"
            mission_attempts.append(attempt)

        dynamic_events = []
        completion_ticks: dict[str, int] = {}
        collision_count = 0
        waiting_count = 0
        reservation_conflicts = 0
        deadlock_detections = 0
        deadlock_resolutions = 0
        ticks_executed = 0
        for tick_index in range(1, max_ticks + 1):
            unfinished = [
                mission_id
                for mission_id in mission_ids
                if (db.get(models.Mission, mission_id) is not None)
                and db.get(models.Mission, mission_id).status not in {"DELIVERED", "CANCELLED"}
            ]
            if not unfinished:
                break
            response = services.simulation.tick(
                db,
                SimulationTickRequest(
                    warehouse_id=generated.id,
                    mission_ids=unfinished,
                    reservation_mode=reservation_mode,
                ),
            )
            ticks_executed = tick_index
            waiting_count += sum(item.status == "WAITING" for item in response.results)
            reservation_conflicts += int(response.reservation_conflict_detected)
            deadlock_detections += int(response.deadlock_detected)
            deadlock_resolutions += int(response.deadlock_resolved)
            current = services.state.snapshot(db, generated.id)
            occupied = [
                (item["location"]["x"], item["location"]["y"])
                for item in current["robots"]
            ]
            collision_count += int(len(occupied) != len(set(occupied)))
            for mission_id in mission_ids:
                mission = db.get(models.Mission, mission_id)
                if mission and mission.status == "DELIVERED" and mission_id not in completion_ticks:
                    completion_ticks[mission_id] = tick_index
            if dynamic_obstacle and tick_index == 1:
                occupied_set = {
                    (robot["location"]["x"], robot["location"]["y"])
                    for robot in current["robots"]
                }
                injected = False
                for robot in current["robots"]:
                    path = robot.get("current_path", [])
                    if not path:
                        continue
                    location = path[0]
                    cell = (location["x"], location["y"])
                    if cell in occupied_set:
                        continue
                    event = services.state.record_dynamic_event(
                        db,
                        generated.id,
                        DynamicEventCreate(
                            event_type=DynamicEventType.OBSTACLE_ADDED,
                            location=Location(x=cell[0], y=cell[1]),
                            details={"generated_by": "evaluation_dynamic_obstacle", "seed": seed},
                            source="procedural",
                        ),
                    )
                    dynamic_events.append(
                        {
                            "event_id": event.id,
                            "event_type": event.event_type,
                            "location": {"x": cell[0], "y": cell[1]},
                            "state_version": event.state_version,
                        }
                    )
                    injected = True
                    break
                if not injected:
                    dynamic_events.append({"event_type": "OBSTACLE_NOT_INJECTED", "reason": "No unoccupied future path cell was available"})

        final_snapshot = services.state.snapshot(db, generated.id)
        mission_records = []
        for mission_id in mission_ids:
            mission = db.get(models.Mission, mission_id)
            mission_records.append(
                {
                    "mission_id": mission_id,
                    "status": mission.status if mission else "MISSING",
                    "execution_state": mission.execution_state if mission else "MISSING",
                    "completion_tick": completion_ticks.get(mission_id),
                    "robot_id": mission.assigned_robot_id if mission else None,
                }
            )
        final_status_by_mission = {item["mission_id"]: item["status"] for item in mission_records}
        for attempt in mission_attempts:
            if attempt["mission_id"] in final_status_by_mission:
                attempt["status"] = final_status_by_mission[attempt["mission_id"]]
        execution_events = (
            db.query(models.MissionExecutionEvent)
            .filter(models.MissionExecutionEvent.mission_id.in_(mission_ids))
            .all()
            if mission_ids
            else []
        )
        movement_count = sum(event.event_type == "MOVE_PROGRESS" for event in execution_events)
        charge_count = sum(event.event_type == "CHARGE_COMPLETED" for event in execution_events)
        recovery_events = (
            db.query(models.MissionRecoveryEvent)
            .filter(models.MissionRecoveryEvent.mission_id.in_(mission_ids))
            .all()
            if mission_ids
            else []
        )
        energy_consumed = sum(
            float(db.get(models.Robot, event.robot_id).energy_per_cell)
            for event in execution_events
            if event.event_type == "MOVE_PROGRESS" and db.get(models.Robot, event.robot_id)
        )
        success = bool(mission_attempts) and all(item["status"] == "DELIVERED" for item in mission_attempts)
        return {
            "experiment_id": f"seed-{seed}-{strategy}-{reservation_mode}-dyn{int(dynamic_obstacle)}-imp{int(impossible_mission)}",
            "seed": seed,
            "execution_mode": "simulator_test_mode",
            "strategy": strategy,
            "reservation_mode": reservation_mode,
            "scenario": {
                "width": width,
                "height": height,
                "shelf_ratio": shelf_ratio,
                "robot_count": robot_count,
                "package_count": package_count,
                "charging_station_count": charging_station_count,
                "battery_profile": applied_batteries,
                "station_availability": station_availability,
                "dynamic_obstacle_requested": dynamic_obstacle,
                "impossible_mission": impossible_mission,
            },
            "timestamp_utc": utc_timestamp(),
            "allocation": allocation_records,
            "planning_statuses": planning_statuses,
            "missions": mission_attempts,
            "simulated_missions": mission_records,
            "success": success,
            "failure_count": sum(item["status"] != "DELIVERED" for item in mission_attempts),
            "ticks_executed": ticks_executed,
            "waiting_steps": waiting_count,
            "reservation_conflict_ticks": reservation_conflicts,
            "collision_count": collision_count,
            "deadlock_detections": deadlock_detections,
            "deadlock_resolutions": deadlock_resolutions,
            "movement_count": movement_count,
            "path_cost": float(movement_count),
            "energy_consumed": energy_consumed,
            "charging_frequency": charge_count,
            "recovery_attempt_count": len(recovery_events),
            "local_recovery_count": sum("LOCAL" in event.recovery_strategy.upper() for event in recovery_events),
            "mission_level_recovery_count": sum("MISSION" in event.recovery_strategy.upper() for event in recovery_events),
            "recovery_success_count": sum(event.final_outcome in {"LOCAL_RECOVERED", "REVISED", "NO_CHANGE"} for event in recovery_events),
            "recovery_events": [
                {
                    "recovery_event_id": event.id,
                    "mission_id": event.mission_id,
                    "recovery_strategy": event.recovery_strategy,
                    "llm_invoked": event.llm_invoked,
                    "recovery_time_ms": event.recovery_time_ms,
                    "additional_path_cost": event.additional_path_cost,
                    "final_outcome": event.final_outcome,
                    "details": json.loads(event.details_json),
                }
                for event in recovery_events
            ],
            "dynamic_events": dynamic_events,
            "final_robot_positions": [
                {"robot_id": item["id"], "location": item["location"], "battery_level": item["battery_level"]}
                for item in final_snapshot["robots"]
            ],
            "final_state_version": final_snapshot["warehouse"]["state_version"],
        }
    finally:
        db.close()
        services.database.engine.dispose()


def run_simulator_study(
    config: dict[str, Any],
    output_dir: Path,
    *,
    strategies: tuple[AllocationStrategy, ...] = (
        "highest_battery",
        "nearest_available",
        "minimum_completion_time",
        "energy_aware",
    ),
    reservation_modes: tuple[str, ...] = ("sequential", "time_reservation"),
) -> dict[str, Any]:
    """Run a reproducible Cartesian scenario matrix with saved seeds and states."""
    output_dir.mkdir(parents=True, exist_ok=True)
    trials = []
    dimensions = config.get("grid_dimensions", [[10, 10]])
    densities = config.get("shelf_ratios", [0.08])
    seeds = config.get("seeds", [17])
    robot_counts = config.get("robot_counts", [2])
    package_counts = config.get("package_counts", [2])
    station_counts = config.get("charging_station_counts", [1])
    battery_profiles = config.get("battery_profiles", [[55, 85]])
    station_availability_values = config.get("charging_station_availability", ["all_available"])
    dynamic_flags = config.get("dynamic_obstacle", [False])
    impossible_flags = config.get("impossible_mission", [False])
    max_ticks = int(config.get("max_ticks", 250))
    for seed in seeds:
        for width, height in dimensions:
            for density in densities:
                for robot_count in robot_counts:
                    for package_count in package_counts:
                        for station_count in station_counts:
                            for battery_profile in battery_profiles:
                                for station_availability in station_availability_values:
                                    for dynamic_obstacle in dynamic_flags:
                                        for impossible in impossible_flags:
                                            for strategy in strategies:
                                                for mode in reservation_modes:
                                                    trials.append(
                                                        _run_simulator_trial(
                                                            seed=int(seed),
                                                            width=int(width),
                                                            height=int(height),
                                                            shelf_ratio=float(density),
                                                            robot_count=int(robot_count),
                                                            package_count=int(package_count),
                                                            charging_station_count=int(station_count),
                                                            battery_profile=[float(item) for item in battery_profile],
                                                            station_availability=str(station_availability),
                                                            strategy=strategy,
                                                            reservation_mode=mode,
                                                            dynamic_obstacle=bool(dynamic_obstacle),
                                                            impossible_mission=bool(impossible),
                                                            max_ticks=max_ticks,
                                                        )
                                                    )
    grouped: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for trial in trials:
        grouped[(trial["strategy"], trial["reservation_mode"])].append(trial)
    summaries = []
    for (strategy, mode), group in sorted(grouped.items()):
        summaries.append(
            {
                "strategy": strategy,
                "reservation_mode": mode,
                "scenario_count": len(group),
                "success": count_outcomes(item["success"] for item in group),
                "mission_failures": sum(item["failure_count"] for item in group),
                "collisions": sum(item["collision_count"] for item in group),
                "deadlock_detections": sum(item["deadlock_detections"] for item in group),
                "deadlock_resolutions": sum(item["deadlock_resolutions"] for item in group),
                "waiting_steps": sum(item["waiting_steps"] for item in group),
                "reservation_conflict_ticks": sum(item["reservation_conflict_ticks"] for item in group),
                "ticks": summarize(item["ticks_executed"] for item in group),
                "energy_consumed": summarize(item["energy_consumed"] for item in group),
                "charging_frequency": summarize(item["charging_frequency"] for item in group),
                "path_cost": summarize(item["path_cost"] for item in group),
                "recovery_attempts": sum(item["recovery_attempt_count"] for item in group),
                "local_recoveries": sum(item["local_recovery_count"] for item in group),
                "mission_level_recoveries": sum(item["mission_level_recovery_count"] for item in group),
                "recovery_successes": sum(item["recovery_success_count"] for item in group),
                "recovery_time_ms": summarize(
                    event["recovery_time_ms"]
                    for item in group
                    for event in item["recovery_events"]
                ),
            }
        )
    paired_groups: dict[str, dict[str, dict[str, Any]]] = defaultdict(dict)
    for trial in trials:
        scenario_key = dict(trial["scenario"])
        scenario_key["battery_profile"] = [
            item["battery_level"] for item in scenario_key["battery_profile"]
        ]
        pair_key = json.dumps(
            {
                "seed": trial["seed"],
                "strategy": trial["strategy"],
                "scenario": scenario_key,
            },
            sort_keys=True,
        )
        paired_groups[pair_key][trial["reservation_mode"]] = trial
    paired_differences = []
    for pair_key, modes in paired_groups.items():
        sequential = modes.get("sequential")
        reserved = modes.get("time_reservation")
        if not sequential or not reserved:
            continue
        paired_differences.append(
            {
                "pair_id": pair_key,
                "seed": reserved["seed"],
                "strategy": reserved["strategy"],
                "success_rate_difference_reservation_minus_sequential": int(reserved["success"]) - int(sequential["success"]),
                "ticks_difference_reservation_minus_sequential": reserved["ticks_executed"] - sequential["ticks_executed"],
                "energy_difference_reservation_minus_sequential": reserved["energy_consumed"] - sequential["energy_consumed"],
                "collision_difference_reservation_minus_sequential": reserved["collision_count"] - sequential["collision_count"],
            }
        )
    paired_comparisons = {
        "design": "paired by seed, allocation strategy, and scenario configuration",
        "pair_count": len(paired_differences),
        "reservation_minus_sequential": {
            metric: summarize(row[metric] for row in paired_differences)
            for metric in (
                "success_rate_difference_reservation_minus_sequential",
                "ticks_difference_reservation_minus_sequential",
                "energy_difference_reservation_minus_sequential",
                "collision_difference_reservation_minus_sequential",
            )
        },
        "records": paired_differences,
    }
    result = {
        "experiment": "procedural_simulator_and_allocation_study",
        "timestamp_utc": utc_timestamp(),
        "execution_mode": "simulator_test_mode",
        "environment": environment_metadata(Settings(planner_mode="test")),
        "configuration": config,
        "trial_count": len(trials),
        "summaries": summaries,
        "paired_comparisons": paired_comparisons,
        "records": trials,
    }
    _write_json(output_dir / "simulator_results.json", result)
    _write_jsonl(output_dir / "simulator_raw.jsonl", trials)
    _write_records_csv(output_dir / "simulator_raw.csv", trials)
    _write_simulator_report(output_dir / "simulator_report.md", result)
    _write_simulator_svg(output_dir / "simulator_comparison.svg", summaries)
    return result


def _write_simulator_report(path: Path, result: dict[str, Any]) -> None:
    lines = [
        "# Procedural simulator evaluation",
        "",
        f"Generated: {result['timestamp_utc']}",
        "",
        "Execution mode: deterministic simulator and parser. These are not GPT-4o results.",
        "",
        f"Scenario trials: {result['trial_count']}",
        "",
        "| Allocation | Tick scheduler | Scenarios | Deliveries | Failures | Collisions | Waits | Mean ticks | Mean energy |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for item in result["summaries"]:
        lines.append(
            "| {strategy} | {mode} | {count} | {success} | {failures} | {collisions} | {waits} | {ticks} | {energy} |".format(
                strategy=item["strategy"],
                mode=item["reservation_mode"],
                count=item["scenario_count"],
                success=item["success"]["success_count"],
                failures=item["mission_failures"],
                collisions=item["collisions"],
                waits=item["waiting_steps"],
                ticks=_fmt_mean(item["ticks"]["mean"]),
                energy=_fmt_mean(item["energy_consumed"]["mean"]),
            )
        )
    lines.extend(
        [
            "",
            "All summary values above are calculated from `simulator_raw.jsonl`. See each raw record for the seed, initial state, assignments, event log, and final robot positions.",
            "",
            f"Paired scheduler comparisons: n={result['paired_comparisons']['pair_count']}. Mean tick difference (reservation minus sequential): {_fmt_mean(result['paired_comparisons']['reservation_minus_sequential']['ticks_difference_reservation_minus_sequential']['mean'])}; mean energy difference: {_fmt_mean(result['paired_comparisons']['reservation_minus_sequential']['energy_difference_reservation_minus_sequential']['mean'])}.",
            "",
            "The reported 95% confidence intervals use a normal approximation and are descriptive for the recorded sample sizes. They do not establish statistical significance.",
            "",
        ]
    )
    path.write_text("\n".join(lines), encoding="utf-8")


def _write_live_project_report(path: Path, result: dict[str, Any]) -> None:
    metrics = result["metrics"]
    source = result["source_state"]
    success = metrics["mission_delivery_success_rate"]
    lines = [
        "# Live project-data evaluation",
        "",
        f"Generated: {result['timestamp_utc']}",
        "",
        f"Execution mode: {result['execution_mode']}",
        "",
        "This report was run against a SQLite snapshot of the user's project database. "
        "It did not use the fixed 130-command benchmark or procedural generator fixtures.",
        "",
        f"Source database: `{result['source_database']}`",
        f"Warehouse: `{result['warehouse_name']}` ({result['warehouse_id']})",
        "",
        "## Source state",
        "",
        f"- Warehouse dimensions: {source['width']} × {source['height']}",
        f"- Robots: {source['robot_count']}",
        f"- Packages: {source['package_count']} ({source['ready_package_count']} READY)",
        f"- Charging stations: {source['charging_station_count']}",
        f"- Blocked cells: {source['blocked_cell_count']}; restricted cells: {source['restricted_cell_count']}",
        f"- Source state version: {source['warehouse_state_version']}",
        "",
        "## Measured pipeline outcomes",
        "",
        f"- Package attempts: {metrics['sample_count']}",
        f"- Plan READY rate: {_fmt_mean(metrics['plan_ready_rate'])}",
        f"- Constraint VALID rate: {_fmt_mean(metrics['constraint_valid_rate'])}",
        f"- Delivery success: {success['success_count']}/{success['sample_count']} ({_fmt_mean(success['success_rate'])})",
        f"- API requests sent: {metrics['api_request_count']}; API failures: {metrics['api_failure_count']}",
        f"- Mean planning latency (ms): {_fmt_mean(metrics['planning_latency_ms']['mean'])}",
        f"- Total waits: {metrics['waiting_steps']}; reservation-conflict ticks: {metrics['reservation_conflict_ticks']}",
        f"- Total collisions recorded: {metrics['collision_count']}",
        "",
        "All per-package instructions, extracted intents, plan/validation statuses, raw model traces (when real mode is used), simulator events, and errors are in `live_project_raw.jsonl` and `live_project_raw.csv`.",
    ]
    path.write_text("\n".join(lines), encoding="utf-8")


def _write_live_project_figure(output_dir: Path, result: dict[str, Any]) -> None:
    plt = _pyplot()

    records = result.get("records", [])

    figure, axis = plt.subplots(
        figsize=(10, 6),
        constrained_layout=True
    )

    if records:
        stages = [
            ("Plan READY", "planning_status", "READY", 3),
            ("Constraints VALID", "validation_status", "VALID", 2),
            ("Delivered", "delivered", True, 1),
        ]

        success_x = []
        success_y = []
        failure_x = []
        failure_y = []

        for index, record in enumerate(records, start=1):
            for label, key, expected, y_position in stages:
                passed = record.get(key) == expected

                if passed:
                    success_x.append(index)
                    success_y.append(y_position)
                else:
                    failure_x.append(index)
                    failure_y.append(y_position)

        axis.scatter(
            success_x,
            success_y,
            color="#4a8f62",
            marker="o",
            s=75,
            label="Successful"
        )

        axis.scatter(
            failure_x,
            failure_y,
            color="#d9534f",
            marker="x",
            s=75,
            label="Unsuccessful"
        )

        axis.set_yticks([1, 2, 3])
        axis.set_yticklabels([
            "Delivered",
            "Constraints VALID",
            "Plan READY"
        ])

        axis.set_xlabel("Package attempt index")
        axis.set_ylabel("Evaluation stage")
        axis.set_title(
            f"Live Project Evaluation: {result['warehouse_name']}"
        )

        axis.set_xticks(range(1, len(records) + 1))
        axis.legend()
        axis.grid(axis="x", linestyle="--", alpha=0.4)
        axis.set_axisbelow(True)

    else:
        axis.text(
            0.5, 0.5,
            "No package attempt data available",
            ha="center",
            va="center"
        )
        axis.set_title("Live Project Evaluation")

    figure.savefig(
        output_dir / "live_project_metrics.svg",
        format="svg",
        bbox_inches="tight"
    )

    figure.savefig(
        output_dir / "live_project_metrics.png",
        dpi=300,
        bbox_inches="tight"
    )

    plt.close(figure)




def _write_live_command_figure(output_dir: Path, result: dict[str, Any]) -> None:
    plt = _pyplot()
    import math

    metrics = result["metrics"]

    labels = [
        "Schema",
        "Package",
        "Destination",
        "Robot",
        "Plan",
        "Constraints",
        "Delivered"
    ]

    values = [
        metrics["schema_validity_rate"],
        metrics["package_reference_grounding_rate"],
        metrics["destination_grounding_rate"],
        metrics["robot_grounding_rate"],
        metrics["plan_ready_rate"],
        metrics["constraint_valid_rate"],
        metrics["delivery_success_rate"]["success_rate"],
    ]

    angles = [
        2 * math.pi * index / len(labels)
        for index in range(len(labels))
    ]

    # Close the radar polygon
    angles += angles[:1]
    values += values[:1]

    figure, axis = plt.subplots(
        figsize=(8, 8),
        subplot_kw={"polar": True},
        constrained_layout=True
    )

    axis.plot(
        angles,
        values,
        linewidth=2.5,
        marker="o",
        markersize=7,
        label="Live command performance"
    )

    axis.fill(
        angles,
        values,
        alpha=0.25
    )

    axis.set_xticks(angles[:-1])
    axis.set_xticklabels(labels)

    axis.set_ylim(0, 1)
    axis.set_yticks([0.2, 0.4, 0.6, 0.8, 1.0])
    axis.set_yticklabels(["20%", "40%", "60%", "80%", "100%"])

    axis.set_title(
        f"Live Command Evaluation - Radar Chart\n"
        f"{result['warehouse_name']}",
        pad=25
    )

    axis.legend(
        loc="upper right",
        bbox_to_anchor=(1.25, 1.1)
    )

    figure.savefig(
        output_dir / "live_command_accuracy.svg",
        format="svg",
        bbox_inches="tight"
    )

    figure.savefig(
        output_dir / "live_command_accuracy.png",
        dpi=300,
        bbox_inches="tight"
    )

    plt.close(figure)

def _write_live_simulator_figure(output_dir: Path, result: dict[str, Any]) -> None:
    plt = _pyplot()
    metrics = result["metrics"]
    success = metrics["delivery_success"]["success_rate"]
    figure, axes = plt.subplots(1, 3, figsize=(12, 4.5), constrained_layout=True)
    axes[0].bar(["Delivered"], [success], color="#4a8f62")
    axes[0].set_ylim(0, 1.05)
    axes[0].set_title("Delivery success")
    axes[1].bar(["Ticks", "Energy"], [metrics["ticks"]["mean"] or 0.0, metrics["energy_consumed"]["mean"] or 0.0], color=["#137c8b", "#d08736"])
    axes[1].set_title("Mean execution cost")
    axes[2].bar(
        ["Waits", "Conflicts", "Collisions", "Deadlocks"],
        [
            metrics["waiting_steps"],
            metrics["reservation_conflict_ticks"],
            metrics["collision_count"],
            metrics["deadlock_detections"],
        ],
        color="#718096",
    )
    axes[2].set_title("Safety events")
    for axis in axes:
        axis.grid(axis="y", color="#d9e2e7", linewidth=0.7)
        axis.set_axisbelow(True)
    figure.suptitle(f"Live project simulator metrics: {result['warehouse_name']}")
    figure.savefig(output_dir / "live_simulator_metrics.svg", format="svg", bbox_inches="tight")
    figure.savefig(output_dir / "live_simulator_metrics.png", dpi=300, bbox_inches="tight")
    plt.close(figure)


def _write_live_bundle_report(path: Path, manifest: dict[str, Any]) -> None:
    source = manifest["source_state"]
    lines = [
        "# Live project evaluation bundle",
        "",
        f"Generated: {manifest['timestamp_utc']}",
        "",
        f"Execution mode: {manifest['execution_mode']}",
        f"Source database: `{manifest['source_database']}`",
        f"Warehouse: `{manifest['warehouse_name']}` ({manifest['warehouse_id']})",
        "",
        "## Snapshot state",
        "",
        f"- State version: {source['warehouse_state_version']}",
        f"- Dimensions: {source['width']} × {source['height']}",
        f"- Robots: {source['robot_count']}",
        f"- Packages: {source['package_count']} ({source['ready_package_count']} READY)",
        f"- Blocked cells: {source['blocked_cell_count']}; restricted cells: {source['restricted_cell_count']}",
        "",
        "## Tracks",
        "",
        "- `live-project/`: end-to-end planning, validation, reservation simulation, and delivery.",
        "- `live-command/`: grounding of generated live package instructions against authoritative package state.",
        "- `live-rag/`: RAG top-k/threshold ablation using live warehouse policies and labelled policy queries.",
        "- `live-simulator/`: simulator metrics from the actual live package missions.",
        "",
        "Each track contains raw JSON/CSV records and a generated figure. The fixed 130-command benchmark and generated multi-scenario simulator matrix remain separate experiments.",
        "",
        "## Limitations",
        "",
    ]
    lines.extend(f"- {item}" for item in manifest["limitations"])
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _fmt_mean(value: Any) -> str:
    return "NA" if value is None else f"{float(value):.2f}"


def _write_simulator_svg(path: Path, summaries: list[dict[str, Any]]) -> None:
    plt = _pyplot()
    strategies = sorted({item["strategy"] for item in summaries})
    modes = ["sequential", "time_reservation"]
    lookup = {(item["strategy"], item["reservation_mode"]): item for item in summaries}
    figure, axes = plt.subplots(1, 3, figsize=(14, 4.8), constrained_layout=False)
    positions = list(range(len(strategies)))
    bar_width = 0.34
    colors = {"sequential": "#718096", "time_reservation": "#137c8b"}
    metrics = (
        ("success", "Scenario delivery success rate", lambda item: item["success"]["success_rate"]),
        ("ticks", "Mean simulator ticks", lambda item: item["ticks"]["mean"]),
        ("energy_consumed", "Mean energy units consumed", lambda item: item["energy_consumed"]["mean"]),
    )
    for axis, (metric, title, value_for) in zip(axes, metrics):
        for mode_index, mode in enumerate(modes):
            values = [
                value_for(lookup[(strategy, mode)])
                if (strategy, mode) in lookup and lookup[(strategy, mode)][metric] is not None
                else 0.0
                for strategy in strategies
            ]
            x = [position + (mode_index - 0.5) * bar_width for position in positions]
            axis.bar(x, values, width=bar_width, label=mode.replace("_", " ").title(), color=colors[mode])
        axis.set_xticks(positions, [item.replace("_", "\n") for item in strategies])
        axis.set_title(title)
        axis.grid(axis="y", color="#d9e2e7", linewidth=0.7)
        axis.set_axisbelow(True)
    axes[0].set_ylim(0, 1.05)
    figure.suptitle("Warehouse simulator allocation and scheduler comparison", y=0.98)
    figure.legend(
        ["Sequential", "Time Reservation"],
        loc="upper center",
        bbox_to_anchor=(0.5, 0.92),
        ncol=2,
        frameon=False,
    )
    figure.text(
        0.01,
        0.01,
        "Simulator-only test-mode results. Sample counts and trial records are in simulator_results.json.",
        fontsize=8,
        color="#52636d",
    )
    figure.subplots_adjust(top=0.78, bottom=0.25, left=0.055, right=0.99, wspace=0.28)
    figure.savefig(path, format="svg", bbox_inches="tight")
    figure.savefig(path.with_suffix(".png"), dpi=300, bbox_inches="tight")
    plt.close(figure)


def _pyplot():
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    return plt


def _write_command_figure(output_dir: Path, result: dict[str, Any]) -> None:
    plt = _pyplot()
    categories = list(result["per_category"])
    intent = [result["per_category"][key]["intent_classification_accuracy"] for key in categories]
    downstream = [result["per_category"][key]["downstream_validation_accuracy"] for key in categories]
    figure, axis = plt.subplots(figsize=(12.5, 7.5), constrained_layout=True)
    positions = list(range(len(categories)))
    height = 0.36
    axis.barh([item - height / 2 for item in positions], intent, height, label="Intent class", color="#137c8b")
    axis.barh([item + height / 2 for item in positions], downstream, height, label="ConstraintEngine decision", color="#d08736")
    axis.set_yticks(positions, [item.replace("_", " ") for item in categories])
    axis.set_xlim(0, 1.05)
    axis.set_xlabel("Accuracy against the fixed case labels")
    axis.set_title(f"Mission command benchmark ({', '.join(result['execution_modes'])})")
    axis.grid(axis="x", color="#d9e2e7", linewidth=0.7)
    axis.set_axisbelow(True)
    axis.legend(frameon=False, loc="lower right")
    figure.savefig(output_dir / "mission_command_accuracy.svg", format="svg", bbox_inches="tight")
    figure.savefig(output_dir / "mission_command_accuracy.png", dpi=300, bbox_inches="tight")
    plt.close(figure)



def _write_rag_figure(output_dir: Path, result: dict[str, Any]) -> None:
    plt = _pyplot()
    rows = result["summaries"]

    labels = [
        "No RAG" if item["top_k"] == 0
        else f"k={item['top_k']}, t={item['similarity_threshold']:.2f}"
        for item in rows
    ]

    values = [item["f1"] or 0.0 for item in rows]

    figure, axis = plt.subplots(figsize=(12.5, 6.5), constrained_layout=True)

    # Line graph
    axis.plot(
        range(len(rows)),
        values,
        marker="o",
        linestyle="-",
        color="#137c8b",
        linewidth=2,
        markersize=7
    )

    axis.set_xticks(range(len(rows)), labels, rotation=35, ha="right")
    axis.set_ylim(0, 1.05)
    axis.set_ylabel("F1 on queries with relevant policy labels")
    axis.set_xlabel("Retrieval configuration")
    axis.set_title(f"Warehouse policy retrieval ({result['execution_mode']})")

    axis.grid(axis="y", color="#d9e2e7", linewidth=0.7)
    axis.set_axisbelow(True)

    figure.savefig(output_dir / "rag_f1.svg", format="svg", bbox_inches="tight")
    figure.savefig(output_dir / "rag_f1.png", dpi=300, bbox_inches="tight")

    plt.close(figure)



def _write_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2, default=str) + "\n", encoding="utf-8")


def _write_jsonl(path: Path, rows: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "\n".join(json.dumps(row, ensure_ascii=False, default=str) for row in rows) + "\n",
        encoding="utf-8",
    )


def _write_records_csv(path: Path, rows: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if not rows:
        path.write_text("", encoding="utf-8")
        return
    fields = list(dict.fromkeys(key for row in rows for key in row))
    with path.open("w", encoding="utf-8-sig", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=fields, extrasaction="ignore")
        writer.writeheader()
        for row in rows:
            writer.writerow(
                {
                    key: json.dumps(value, ensure_ascii=False, default=str)
                    if isinstance(value, (dict, list))
                    else value
                    for key, value in row.items()
                }
            )

