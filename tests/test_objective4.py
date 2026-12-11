from pathlib import Path

from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app


def make_client(tmp_path: Path) -> TestClient:
    settings = Settings(
        database_url=f"sqlite:///{tmp_path / 'objective4.db'}",
        planner_mode="test",
        rag_index_path=str(tmp_path / "warehouse.faiss"),
    )
    return TestClient(create_app(settings))


def fixture(client: TestClient):
    warehouse = client.post(
        "/warehouses", json={"name": "Objective 4 Warehouse", "width": 10, "height": 10}
    ).json()
    robot = client.post(
        f"/warehouses/{warehouse['id']}/robots",
        json={"name": "R-A", "location": {"x": 0, "y": 0}, "energy_per_cell": 1.0},
    ).json()
    package = client.post(
        f"/warehouses/{warehouse['id']}/packages",
        json={
            "reference": "PKG-O4",
            "weight": 1.0,
            "pickup_location": {"x": 3, "y": 3},
            "destination": {"x": 8, "y": 8},
            "sender_reference": "objective-4",
        },
    ).json()
    return warehouse["id"], robot["id"], package["id"]


def create_plan(client: TestClient, warehouse_id: str, robot_id: str, package_id: str):
    mission = client.post(
        f"/warehouses/{warehouse_id}/missions", json={"package_id": package_id}
    ).json()
    mission_id = mission["id"]
    assert client.post(
        f"/missions/{mission_id}/assign", json={"robot_id": robot_id}
    ).status_code == 201
    planned = client.post(
        "/planning/mission",
        json={
            "warehouse_id": warehouse_id,
            "mission_id": mission_id,
            "instruction": "Deliver package PKG-O4 to (8, 8)",
        },
    ).json()
    assert planned["status"] == "READY"
    return mission_id, planned["plan_version_id"]


def test_local_route_recovery_is_distinct_from_llm_revision(tmp_path: Path):
    client = make_client(tmp_path)
    warehouse_id, robot_id, package_id = fixture(client)
    mission_id, plan_version_id = create_plan(client, warehouse_id, robot_id, package_id)

    first_step = client.post(
        "/simulation/step",
        json={
            "warehouse_id": warehouse_id,
            "mission_id": mission_id,
            "robot_id": robot_id,
            "plan_version_id": plan_version_id,
        },
    )
    assert first_step.json()["status"] == "MOVED"
    next_cell = first_step.json()["robot"]["current_path"][0]
    blocked = client.post(
        f"/warehouses/{warehouse_id}/dynamic-events",
        json={"event_type": "OBSTACLE_ADDED", "location": next_cell},
    )
    assert blocked.status_code == 201

    recovered = client.post(
        f"/missions/{mission_id}/recover",
        json={"trigger_event_id": blocked.json()["id"], "plan_version_id": plan_version_id},
    )
    assert recovered.status_code == 200
    body = recovered.json()
    assert body["status"] == "LOCAL_RECOVERED"
    assert body["llm_invoked"] is False
    assert body["strategy"] == "LOCAL_PATH_RECOVERY"
    assert body["new_route"]
    assert body["route_candidates"]
    assert next(item for item in body["route_candidates"] if item["selected"])["path"] == body["new_route"]
    assert body["failure_explanations"]
    assert body["recovery_options"]
    assert "diagnosis_quality" not in body
    assert all("confidence" not in item for item in body["failure_explanations"])
    assert body["plan_version_id"] != plan_version_id

    history = client.get(f"/missions/{mission_id}/recovery-events")
    assert history.status_code == 200
    assert history.json()[-1]["final_outcome"] == "LOCAL_RECOVERED"
    assert history.json()[-1]["llm_invoked"] is False
    assert history.json()[-1]["details"]["route_candidates"]
    assert history.json()[-1]["details"]["failure_explanations"]

    resumed = client.post(
        "/simulation/step",
        json={
            "warehouse_id": warehouse_id,
            "mission_id": mission_id,
            "robot_id": robot_id,
            "plan_version_id": body["plan_version_id"],
        },
    )
    assert resumed.status_code == 200
    assert resumed.json()["status"] == "MOVED"


def test_simulation_tick_surfaces_recovered_routes_to_the_operator(tmp_path: Path):
    client = make_client(tmp_path)
    warehouse_id, robot_id, package_id = fixture(client)
    mission_id, plan_version_id = create_plan(client, warehouse_id, robot_id, package_id)

    first_step = client.post(
        "/simulation/step",
        json={
            "warehouse_id": warehouse_id,
            "mission_id": mission_id,
            "robot_id": robot_id,
            "plan_version_id": plan_version_id,
        },
    )
    assert first_step.json()["status"] == "MOVED"
    next_cell = first_step.json()["robot"]["current_path"][0]
    blocked = client.post(
        f"/warehouses/{warehouse_id}/dynamic-events",
        json={"event_type": "OBSTACLE_ADDED", "location": next_cell},
    )
    assert blocked.status_code == 201

    tick = client.post(
        "/simulation/tick",
        json={"warehouse_id": warehouse_id, "mission_ids": [mission_id]},
    )
    assert tick.status_code == 200
    result = tick.json()["results"][0]
    assert result["status"] == "MOVED"
    assert result["plan_version_id"] != plan_version_id
    assert len(result["route_candidates"]) >= 2
    assert any(candidate["label"] == "Route A" for candidate in result["route_candidates"])
    assert any(candidate["label"] == "Route B" for candidate in result["route_candidates"])
    selected = next(candidate for candidate in result["route_candidates"] if candidate["selected"])
    assert selected["energy_cost"] == min(candidate["energy_cost"] for candidate in result["route_candidates"])


def test_mission_revision_adds_charge_and_never_executes_unvalidated_plan(tmp_path: Path):
    client = make_client(tmp_path)
    warehouse_id, robot_id, package_id = fixture(client)
    station = client.post(
        f"/warehouses/{warehouse_id}/charging-stations",
        json={"name": "CHG-A", "location": {"x": 0, "y": 0}},
    )
    assert station.status_code == 201
    mission_id, plan_version_id = create_plan(client, warehouse_id, robot_id, package_id)

    battery_event = client.post(
        f"/warehouses/{warehouse_id}/dynamic-events",
        json={
            "event_type": "BATTERY_CHANGED",
            "robot_id": robot_id,
            "details": {"battery_level": 1.0},
        },
    )
    assert battery_event.status_code == 201
    revised = client.post(
        f"/missions/{mission_id}/recover",
        json={"trigger_event_id": battery_event.json()["id"], "plan_version_id": plan_version_id},
    )
    assert revised.status_code == 200
    body = revised.json()
    assert body["status"] == "REVISED"
    assert body["strategy"] == "MISSION_TEST_REVISION"
    assert body["llm_invoked"] is False
    assert body["validation"]["status"] == "VALID"

    plan_versions = client.get(f"/missions/{mission_id}/plan-versions").json()
    assert len(plan_versions) == 2
    revised_plan = plan_versions[-1]["plan"]
    assert revised_plan["route_feasibility"] == "VALID"
    assert revised_plan["execution_status"] == "READY"
    assert revised_plan["actions"][0]["action_type"] == "CHARGE"

    mission = client.get(f"/missions/{mission_id}").json()
    assert mission["execution_state"] == "RESUMED"
    assert mission["status"] != "DELIVERED"


def test_recovery_stops_on_genuine_infeasibility_and_does_not_loop(tmp_path: Path):
    client = make_client(tmp_path)
    warehouse_id, robot_id, package_id = fixture(client)
    mission_id, plan_version_id = create_plan(client, warehouse_id, robot_id, package_id)
    for location in ({"x": 1, "y": 0}, {"x": 0, "y": 1}):
        assert client.post(
            f"/warehouses/{warehouse_id}/dynamic-events",
            json={"event_type": "AISLE_BLOCKED", "location": location},
        ).status_code == 201

    result = client.post(
        f"/missions/{mission_id}/recover",
        json={"plan_version_id": plan_version_id, "max_revision_attempts": 2},
    )
    assert result.status_code == 200
    body = result.json()
    assert body["status"] == "RETRY_EXHAUSTED"
    assert body["revision_count"] == 2
    assert body["plan_version_id"] is None
    assert any(item["constraint_type"] == "PATH_FEASIBILITY" for item in body["violations"])
    assert client.get(f"/missions/{mission_id}").json()["execution_state"] == "FAILED"
