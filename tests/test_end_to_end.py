from pathlib import Path

from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app


def make_client(tmp_path: Path) -> TestClient:
    return TestClient(create_app(Settings(
        database_url=f"sqlite:///{tmp_path / 'end_to_end.db'}",
        planner_mode="test",
        rag_index_path=str(tmp_path / "warehouse.faiss"),
    )))


def test_planning_validation_simulation_dynamic_recovery_journey(tmp_path: Path):
    client = make_client(tmp_path)
    generated = client.post(
        "/warehouses/generate",
        json={
            "name": "End-to-end warehouse",
            "width": 12,
            "height": 12,
            "seed": 42,
            "shelf_ratio": 0.08,
            "robot_count": 3,
            "package_count": 3,
            "charging_station_count": 2,
        },
    )
    assert generated.status_code == 201
    warehouse_id = generated.json()["warehouse"]["id"]
    state = client.get(f"/warehouses/{warehouse_id}/state").json()
    package = state["packages"][0]
    robot = state["robots"][0]
    instruction = (
        f"Deliver package {package['reference']} urgently to "
        f"({package['destination']['x']}, {package['destination']['y']})"
    )

    initial = client.post(
        "/planning/mission",
        json={"warehouse_id": warehouse_id, "instruction": instruction},
    )
    assert initial.status_code == 200
    initial_body = initial.json()
    assert initial_body["status"] == "READY"
    mission_id = initial_body["mission_id"]
    assert initial_body["retrieved_rules"]

    assigned = client.post(
        f"/missions/{mission_id}/assign",
        json={"robot_id": robot["id"]},
    )
    assert assigned.status_code == 201

    # Assignment is an authoritative mutation, so obtain a fresh plan version.
    replanned = client.post(
        "/planning/mission",
        json={
            "warehouse_id": warehouse_id,
            "mission_id": mission_id,
            "instruction": instruction,
        },
    )
    assert replanned.status_code == 200
    plan_version_id = replanned.json()["plan_version_id"]
    validation = client.post(
        "/constraints/validate",
        json={
            "warehouse_id": warehouse_id,
            "mission_id": mission_id,
            "robot_id": robot["id"],
            "plan_version_id": plan_version_id,
        },
    )
    assert validation.status_code == 200
    assert validation.json()["status"] == "VALID"

    first_step = client.post(
        "/simulation/step",
        json={
            "warehouse_id": warehouse_id,
            "mission_id": mission_id,
            "robot_id": robot["id"],
            "plan_version_id": plan_version_id,
        },
    )
    assert first_step.status_code == 200
    future_path = first_step.json()["robot"]["current_path"]
    assert future_path
    obstacle = client.post(
        f"/warehouses/{warehouse_id}/dynamic-events",
        json={"event_type": "OBSTACLE_ADDED", "location": future_path[0], "source": "e2e-test"},
    )
    assert obstacle.status_code == 201

    recovered_step = client.post(
        "/simulation/step",
        json={
            "warehouse_id": warehouse_id,
            "mission_id": mission_id,
            "robot_id": robot["id"],
            "plan_version_id": plan_version_id,
        },
    )
    assert recovered_step.status_code == 200
    assert recovered_step.json()["status"] in {"MOVED", "PAUSED"}
    recoveries = client.get(f"/missions/{mission_id}/recovery-events")
    assert recoveries.status_code == 200
    assert recoveries.json()


def test_genuinely_infeasible_mission_reports_failure(tmp_path: Path):
    client = make_client(tmp_path)
    warehouse = client.post(
        "/warehouses",
        json={"name": "Infeasible warehouse", "width": 8, "height": 8},
    ).json()
    warehouse_id = warehouse["id"]
    robot = client.post(
        f"/warehouses/{warehouse_id}/robots",
        json={"name": "R-infeasible", "location": {"x": 0, "y": 0}},
    ).json()
    package = client.post(
        f"/warehouses/{warehouse_id}/packages",
        json={
            "reference": "PKG-INF",
            "weight": 1,
            "pickup_location": {"x": 2, "y": 2},
            "destination": {"x": 7, "y": 7},
            "sender_reference": "e2e",
        },
    ).json()
    mission = client.post(
        f"/warehouses/{warehouse_id}/missions",
        json={"package_id": package["id"]},
    ).json()
    assert client.post(
        f"/missions/{mission['id']}/assign",
        json={"robot_id": robot["id"]},
    ).status_code == 201
    plan = client.post(
        "/planning/mission",
        json={
            "warehouse_id": warehouse_id,
            "mission_id": mission["id"],
            "instruction": "Deliver package PKG-INF to (7, 7)",
        },
    ).json()
    for location in ({"x": 1, "y": 0}, {"x": 0, "y": 1}):
        assert client.post(
            f"/warehouses/{warehouse_id}/dynamic-events",
            json={"event_type": "AISLE_BLOCKED", "location": location, "source": "e2e-test"},
        ).status_code == 201
    result = client.post(
        f"/missions/{mission['id']}/recover",
        json={"plan_version_id": plan["plan_version_id"], "max_revision_attempts": 2},
    )
    assert result.status_code == 200
    body = result.json()
    assert body["status"] in {"INFEASIBLE", "RETRY_EXHAUSTED"}
    assert body["plan_version_id"] is None
    assert body["violations"]
