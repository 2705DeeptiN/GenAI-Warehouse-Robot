"""Command-line entry point for reproducible warehouse experiments."""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import time
from datetime import datetime, timezone
from pathlib import Path

from app.config import Settings
from app.evaluation.benchmark_data import write_command_benchmark
from app.evaluation.runner import (
    _write_json,
    environment_metadata,
    read_jsonl,
    run_mission_command_benchmark,
    run_rag_benchmark,
    run_live_project_evaluation,
    run_live_evaluation_bundle,
    run_simulator_study,
)
from app.main import create_app
from app.schemas import WarehouseCreate


PROJECT_ROOT = Path(__file__).resolve().parents[2]
BENCHMARK_PATH = PROJECT_ROOT / "evaluation" / "data" / "mission_commands.jsonl"


def _quick_matrix() -> dict:
    return {
        "seeds": [1701],
        "grid_dimensions": [[8, 8]],
        "shelf_ratios": [0.05],
        "robot_counts": [2],
        "package_counts": [2],
        "charging_station_counts": [1],
        "battery_profiles": [[100.0, 70.0]],
        "dynamic_obstacle": [False, True],
        "impossible_mission": [False],
        "max_ticks": 160,
    }


def _small_rag_fixture(settings: Settings):
    app = create_app(settings)
    services = app.state.services
    db = services.database.session_factory()
    warehouse = services.state.create_warehouse(
        db, WarehouseCreate(name="RAG evaluation fixture", width=8, height=8)
    )
    snapshot = services.state.snapshot(db, warehouse.id)
    services.rag.refresh_live_state(db, warehouse.id, snapshot)
    services.rag.ensure_default_policies(db, warehouse.id)
    db.commit()
    return services, db, warehouse.id


def _database_signature(database_value: str) -> tuple:
    """Return a cheap change signature for the live SQLite database."""
    path = Path(database_value)
    stat = path.stat()
    state_versions: tuple = ()
    try:
        with sqlite3.connect(str(path), timeout=1.0) as connection:
            state_versions = tuple(
                connection.execute(
                    "SELECT id, state_version FROM warehouses ORDER BY id"
                ).fetchall()
            )
    except sqlite3.Error:
        # The UI may hold a short write lock. The file signature still lets the
        # watcher notice the update on the next poll.
        state_versions = ()
    return (stat.st_mtime_ns, stat.st_size, state_versions)


def make_database_path(database_value: str) -> str:
    """Resolve a SQLite path or sqlite:/// URL for the watcher."""
    if database_value.startswith("sqlite:///"):
        database_value = database_value[len("sqlite:///") :]
    return str(Path(database_value).resolve())


def main() -> int:
    parser = argparse.ArgumentParser(description="Run reproducible warehouse evaluation experiments")
    parser.add_argument(
        "experiment",
        choices=("benchmark-missions", "benchmark-rag", "simulator", "live-project", "live-all", "all"),
        nargs="?",
        default="all",
    )
    parser.add_argument("--mode", choices=("test", "real"), default="test")
    parser.add_argument("--output", type=Path, default=PROJECT_ROOT / "evaluation" / "results" / "latest")
    parser.add_argument("--config", type=Path)
    parser.add_argument(
        "--database",
        type=str,
        help="SQLite path or DATABASE_URL for live-project/live-all evaluation; defaults to DATABASE_URL or ./warehouse.db",
    )
    parser.add_argument("--warehouse-id", type=str, help="Warehouse ID for live-project/live-all evaluation")
    parser.add_argument("--max-packages", type=int, default=20, help="Maximum READY packages to attempt in live-project/live-all mode")
    parser.add_argument("--max-ticks", type=int, default=300, help="Maximum simulator ticks per live-project/live-all mission")
    parser.add_argument("--quick", action="store_true", help="Run a small reproducibility smoke matrix")
    parser.add_argument(
        "--watch",
        action="store_true",
        help="For live-all, rerun the live evaluation bundle whenever the SQLite database changes",
    )
    parser.add_argument(
        "--watch-interval",
        type=float,
        default=2.0,
        help="Seconds between live database change checks when --watch is enabled",
    )
    args = parser.parse_args()

    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=True)
    settings = Settings(planner_mode=args.mode)
    if args.experiment in {"live-project", "live-all"}:
        database_value = args.database or os.environ.get("DATABASE_URL", "sqlite:///./warehouse.db")
        if "://" not in database_value:
            database_value = f"sqlite:///{Path(database_value).resolve().as_posix()}"
        live_settings = Settings(
            planner_mode=args.mode,
            database_url=database_value,
            openai_api_key=settings.openai_api_key,
            openai_model=settings.openai_model,
            rag_model_name=settings.rag_model_name,
            openai_timeout_seconds=settings.openai_timeout_seconds,
        )
        if args.mode == "real" and not live_settings.openai_api_key:
            _write_json(
                output / "gpt4o_not_run.json",
                {
                    "experiment": "live_project_data_evaluation",
                    "executed": False,
                    "execution_mode": "real",
                    "reason": "OPENAI_API_KEY is unavailable; live project records retain the planning failure and no deterministic substitution is made.",
                    "timestamp_utc": datetime.now(timezone.utc).isoformat(),
                },
            )
        if args.experiment == "live-project":
            result = run_live_project_evaluation(
                live_settings,
                database_value,
                output,
                warehouse_id=args.warehouse_id,
                max_packages=args.max_packages,
                max_ticks=args.max_ticks,
            )
            print(
                f"Live project warehouse: {result['warehouse_name']} "
                f"({result['metrics']['sample_count']} READY package attempts; {result['execution_mode']})"
            )
            return 0

        database_path = Path(make_database_path(database_value))
        if args.watch:
            print(f"Watching live database: {database_path}")
            print("Press Ctrl+C to stop. A new timestamped bundle is written after each database change.")
            previous_signature = None
            try:
                while True:
                    current_signature = _database_signature(str(database_path))
                    if current_signature != previous_signature:
                        run_output = output / f"run-{datetime.now().strftime('%Y%m%d-%H%M%S')}"
                        bundle = run_live_evaluation_bundle(
                            live_settings,
                            database_value,
                            run_output,
                            warehouse_id=args.warehouse_id,
                            max_packages=args.max_packages,
                            max_ticks=args.max_ticks,
                        )
                        previous_signature = current_signature
                        manifest = bundle["manifest"]
                        print(
                            f"Live bundle: {manifest['warehouse_name']} "
                            f"state {manifest['source_state']['warehouse_state_version']} "
                            f"-> {run_output}"
                        )
                    time.sleep(max(0.25, args.watch_interval))
            except KeyboardInterrupt:
                print("\nLive database watcher stopped.")
                return 0

        bundle = run_live_evaluation_bundle(
            live_settings,
            database_value,
            output,
            warehouse_id=args.warehouse_id,
            max_packages=args.max_packages,
            max_ticks=args.max_ticks,
        )
        manifest = bundle["manifest"]
        print(
            f"Live evaluation bundle: {manifest['warehouse_name']} "
            f"({manifest['source_state']['ready_package_count']} READY packages; {manifest['execution_mode']})"
        )
        return 0
    if args.mode == "test":
        _write_json(
            output / "gpt4o_status.json",
            {
                "experiment": "mission_command_benchmark",
                "executed": False,
                "execution_mode": "deterministic_test_selected",
                "model": settings.openai_model,
                "api_key_present": bool(settings.openai_api_key),
                "reason": "This run was explicitly configured for deterministic test mode; no GPT-4o calls were made.",
                "timestamp_utc": datetime.now(timezone.utc).isoformat(),
            },
        )
    if args.mode == "real" and not settings.openai_api_key and args.experiment in {"benchmark-missions", "all"}:
        _write_json(
            output / "gpt4o_not_run.json",
            {
                "experiment": "mission_command_benchmark",
                "executed": False,
                "execution_mode": "real",
                "model": settings.openai_model,
                "reason": "OPENAI_API_KEY is unavailable; no deterministic results are substituted.",
                "timestamp_utc": datetime.now(timezone.utc).isoformat(),
            },
        )

    if args.experiment in {"benchmark-missions", "all"} and not (
        args.mode == "real" and not settings.openai_api_key
    ):
        if not BENCHMARK_PATH.exists():
            write_command_benchmark(BENCHMARK_PATH)
        app = create_app(
            Settings(
                planner_mode=args.mode,
                openai_api_key=settings.openai_api_key,
                openai_model=settings.openai_model,
                rag_index_path=str(output / "rag-index-unused.faiss"),
            )
        )
        results = run_mission_command_benchmark(
            app.state.services.planner,
            app.state.services.settings,
            read_jsonl(BENCHMARK_PATH),
            output,
        )
        print(f"Mission command cases: {results['sample_count']} ({', '.join(results['execution_modes'])})")

    if args.experiment in {"benchmark-rag", "all"}:
        rag_settings = Settings(
            planner_mode=args.mode,
            rag_index_path=str(output / "rag-index"),
        )
        services, db, warehouse_id = _small_rag_fixture(rag_settings)
        rag_result = run_rag_benchmark(rag_settings, db, warehouse_id, output)
        _write_json(output / "rag_environment.json", environment_metadata(rag_settings))
        db.close()
        services.database.engine.dispose()
        print(f"RAG queries/configurations recorded: {len(rag_result['records'])}")

    if args.experiment in {"simulator", "all"}:
        if args.config:
            config = json.loads(args.config.read_text(encoding="utf-8"))
        elif args.quick:
            config = _quick_matrix()
        else:
            config_path = PROJECT_ROOT / "evaluation" / "configs" / "reproducible_matrix.json"
            config = json.loads(config_path.read_text(encoding="utf-8"))
        simulator_result = run_simulator_study(config, output)
        print(f"Simulator trials: {simulator_result['trial_count']}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
