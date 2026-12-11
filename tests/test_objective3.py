from pathlib import Path

from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app


def make_client(tmp_path: Path) -> TestClient:
    settings = Settings(
        database_url=f"sqlite:///{tmp_path / 'objective3.db'}",
        planner_mode="test",
        rag_index_path=str(tmp_path / "warehouse.faiss"),
    )
    return TestClient(create_app(settings))


def fixture(client: TestClient):
    warehouse = client.post(
        "/warehouses", json={"name": "Objective 3 Warehouse", "width": 10, "height": 10}
    ).json()
    robot = client.post(
        f"/warehouses/{warehouse['id']}/robots",
        json={"name": "R-A", "location": {"x": 0, "y": 0}, "energy_per_cell": 1.0},
    ).json()
    package = client.post(
        f"/warehouses/{warehouse['id']}/packages",
        json={
            "reference": "PKG-O3",
            "weight": 1.0,
            "pickup_location": {"x": 1, "y": 1},
            "destination": {"x": 8, "y": 8},
            "sender_reference": "objective-3",
        },
    ).json()
    return warehouse["id"], robot["id"], package["id"]


def test_astar_reachable_blocked_restricted_and_recovery(tmp_path: Path):
    client = make_client(tmp_path)
    warehouse_id, robot_id, _package_id = fixture(client)
    reachable = client.post(
        "/path/calculate",
        json={"warehouse_id": warehouse_id, "robot_id": robot_id, "destination": {"x": 8, "y": 8}},
    ).json()
    assert reachable["status"] == "FOUND"
    assert reachable["path"][0] == {"x": 0, "y": 0}
    assert reachable["path"][-1] == {"x": 8, "y": 8}
    assert reachable["cost"] == 16

    first_step = reachable["path"][1]
    blocked = client.post(
        f"/warehouses/{warehouse_id}/dynamic-events",
        json={"event_type": "OBSTACLE_ADDED", "location": first_step},
    )
    assert blocked.status_code == 201
    recovered = client.post(
        "/path/calculate",
        json={"warehouse_id": warehouse_id, "robot_id": robot_id, "destination": {"x": 8, "y": 8}},
    ).json()
    assert recovered["status"] == "FOUND"
    assert recovered["path"][1] != first_step
    assert len(recovered["route_candidates"]) >= 1
    assert any(candidate["selected"] for candidate in recovered["route_candidates"])
    selected = next(candidate for candidate in recovered["route_candidates"] if candidate["selected"])
    assert selected["energy_cost"] >= recovered["cost"]

    restricted = client.post(
        f"/warehouses/{warehouse_id}/dynamic-events",
        json={
            "event_type": "RESTRICTED_REGION_ADDED",
            "location": {"x": 8, "y": 8},
        },
    )
    assert restricted.status_code == 201
    no_path = client.post(
        "/path/calculate",
        json={"warehouse_id": warehouse_id, "robot_id": robot_id, "destination": {"x": 8, "y": 8}},
    ).json()
    assert no_path["status"] == "INVALID_DESTINATION"
    assert restricted.json()["previous_state"] == {"8,8": {"blocked": False, "restricted": False}}
    assert restricted.json()["new_state"] == {"8,8": {"blocked": False, "restricted": True}}


def test_constraint_engine_reports_battery_priority_and_collision(tmp_path: Path):
    client = make_client(tmp_path)
    warehouse_id, robot_id, package_id = fixture(client)
    mission = client.post(
        f"/warehouses/{warehouse_id}/missions", json={"package_id": package_id, "priority": 10}
    ).json()
    mission_id = mission["id"]
    assert client.post(f"/missions/{mission_id}/assign", json={"robot_id": robot_id}).status_code == 201
    planned = client.post(
        "/planning/mission",
        json={
            "warehouse_id": warehouse_id,
            "mission_id": mission_id,
            "instruction": "Deliver package PKG-O3 urgently to (8, 8)",
        },
    ).json()
    assert planned["status"] == "READY"

    current_state = client.get(f"/warehouses/{warehouse_id}/state").json()
    priority = client.post(
        "/constraints/validate",
        json={
            "warehouse_id": warehouse_id,
            "mission_id": mission_id,
            "robot_id": robot_id,
            "plan": {
                "mission_id": mission_id,
                "state_version": current_state["warehouse"]["state_version"],
                "actions": [
                    {"action_type": "WAIT", "wait_seconds": 10},
                    {"action_type": "PICKUP", "package_id": package_id, "location": {"x": 1, "y": 1}},
                    {"action_type": "MOVE", "location": {"x": 8, "y": 8}},
                    {"action_type": "DROPOFF", "package_id": package_id, "location": {"x": 8, "y": 8}},
                ],
            },
        },
    )
    assert priority.status_code == 200
    assert any(item["constraint_type"] == "PRIORITY" for item in priority.json()["violations"])

    changed = client.post(
        f"/warehouses/{warehouse_id}/dynamic-events",
        json={
            "event_type": "BATTERY_CHANGED",
            "robot_id": robot_id,
            "details": {"battery_level": 1.0},
        },
    )
    assert changed.status_code == 201
    validation = client.post(
        "/constraints/validate",
        json={
            "warehouse_id": warehouse_id,
            "mission_id": mission_id,
            "robot_id": robot_id,
            "plan_version_id": planned["plan_version_id"],
        },
    ).json()
    assert validation["status"] == "INVALID"
    assert any(item["constraint_type"] == "BATTERY" for item in validation["violations"])
    assert any(item["constraint_type"] == "STATE_VERSION" for item in validation["violations"])

    collision_robot = client.post(
        f"/warehouses/{warehouse_id}/robots",
        json={"name": "R-B", "location": {"x": 2, "y": 0}},
    ).json()
    collision = client.post(
        "/path/calculate",
        json={
            "warehouse_id": warehouse_id,
            "robot_id": robot_id,
            "destination": {"x": 2, "y": 0},
        },
    ).json()
    assert collision["status"] == "INVALID_DESTINATION"
    assert collision_robot["current_mission_id"] is None


def test_generator_is_seeded_and_simulator_moves_one_cell(tmp_path: Path):
    client = make_client(tmp_path)
    first = client.post(
        "/warehouses/generate",
        json={
            "name": "Generated A",
            "width": 12,
            "height": 10,
            "seed": 7,
            "shelf_ratio": 0.2,
            "robot_count": 2,
            "package_count": 2,
            "charging_station_count": 1,
        },
    )
    second = client.post(
        "/warehouses/generate",
        json={
            "name": "Generated B",
            "width": 12,
            "height": 10,
            "seed": 7,
            "shelf_ratio": 0.2,
            "robot_count": 2,
            "package_count": 2,
            "charging_station_count": 1,
        },
    )
    assert first.status_code == 201
    assert second.status_code == 201
    first_state = client.get(f"/warehouses/{first.json()['warehouse']['id']}/state").json()
    second_state = client.get(f"/warehouses/{second.json()['warehouse']['id']}/state").json()
    first_map = [(cell["x"], cell["y"], cell["cell_type"], cell["blocked"]) for cell in first_state["cells"]]
    second_map = [(cell["x"], cell["y"], cell["cell_type"], cell["blocked"]) for cell in second_state["cells"]]
    assert first_map == second_map

    warehouse_id, robot_id, package_id = fixture(client)
    mission = client.post(
        f"/warehouses/{warehouse_id}/missions", json={"package_id": package_id}
    ).json()
    mission_id = mission["id"]
    assert client.post(f"/missions/{mission_id}/assign", json={"robot_id": robot_id}).status_code == 201
    planned = client.post(
        "/planning/mission",
        json={
            "warehouse_id": warehouse_id,
            "mission_id": mission_id,
            "instruction": "Deliver package PKG-O3 to (8, 8)",
        },
    ).json()
    step = client.post(
        "/simulation/step",
        json={
            "warehouse_id": warehouse_id,
            "mission_id": mission_id,
            "robot_id": robot_id,
            "plan_version_id": planned["plan_version_id"],
        },
    )
    assert step.status_code == 200
    body = step.json()
    assert body["status"] == "MOVED"
    assert body["robot"]["location"] in ({"x": 1, "y": 0}, {"x": 0, "y": 1})
    assert body["robot"]["location"] != {"x": 8, "y": 8}


def test_simulator_pauses_and_recovers_after_dynamic_blockage(tmp_path: Path):
    client = make_client(tmp_path)
    warehouse_id, robot_id, package_id = fixture(client)
    mission = client.post(
        f"/warehouses/{warehouse_id}/missions", json={"package_id": package_id}
    ).json()
    mission_id = mission["id"]
    client.post(f"/missions/{mission_id}/assign", json={"robot_id": robot_id})
    planned = client.post(
        "/planning/mission",
        json={
            "warehouse_id": warehouse_id,
            "mission_id": mission_id,
            "instruction": "Deliver package PKG-O3 to (8, 8)",
        },
    ).json()

    for location in ({"x": 1, "y": 0}, {"x": 0, "y": 1}):
        response = client.post(
            f"/warehouses/{warehouse_id}/dynamic-events",
            json={"event_type": "AISLE_BLOCKED", "location": location},
        )
        assert response.status_code == 201

    paused = client.post(
        "/simulation/step",
        json={
            "warehouse_id": warehouse_id,
            "mission_id": mission_id,
            "robot_id": robot_id,
            "plan_version_id": planned["plan_version_id"],
        },
    )
    assert paused.status_code == 200
    assert paused.json()["status"] == "PAUSED"
    assert any(
        item["constraint_type"] in {"PATH_FEASIBILITY", "STATE_VERSION"}
        for item in paused.json()["validation"]["violations"]
    )

    reopened = client.post(
        f"/warehouses/{warehouse_id}/dynamic-events",
        json={"event_type": "AISLE_OPENED", "location": {"x": 1, "y": 0}},
    )
    assert reopened.status_code == 201
    resumed = client.post(
        "/simulation/step",
        json={
            "warehouse_id": warehouse_id,
            "mission_id": mission_id,
            "robot_id": robot_id,
            "plan_version_id": planned["plan_version_id"],
        },
    )
    assert resumed.status_code == 200
    assert resumed.json()["status"] == "MOVED"
    assert resumed.json()["robot"]["location"] == {"x": 1, "y": 0}
