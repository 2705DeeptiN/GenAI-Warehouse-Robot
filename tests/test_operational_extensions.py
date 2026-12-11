from pathlib import Path

from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app


def make_client(tmp_path: Path) -> TestClient:
    return TestClient(
        create_app(
            Settings(
                database_url=f"sqlite:///{tmp_path / 'extensions.db'}",
                planner_mode="test",
                rag_index_path=str(tmp_path / "warehouse.faiss"),
            )
        )
    )


def test_packages_can_be_added_after_generation_and_warehouses_can_be_switched(tmp_path: Path):
    client = make_client(tmp_path)
    first = client.post(
        "/warehouses/generate",
        json={
            "name": "Empty package catalog",
            "width": 8,
            "height": 8,
            "seed": 7,
            "shelf_ratio": 0,
            "robot_count": 1,
            "package_count": 0,
            "charging_station_count": 1,
        },
    )
    assert first.status_code == 201
    first_id = first.json()["warehouse"]["id"]
    assert client.get(f"/warehouses/{first_id}/packages").json() == []

    created_package = client.post(
        f"/warehouses/{first_id}/packages",
        json={
            "reference": "PKG-CREATED-LATER",
            "weight": 2,
            "pickup_location": {"x": 1, "y": 1},
            "destination": {"x": 6, "y": 6},
            "sender_reference": "operator",
        },
    )
    assert created_package.status_code == 201
    assert created_package.json()["reference"] == "PKG-CREATED-LATER"

    pickup_only = client.post(
        f"/warehouses/{first_id}/packages",
        json={"reference": "PKG-PICKUP-ONLY", "pickup_location": {"x": 2, "y": 2}},
    )
    assert pickup_only.status_code == 201
    assert pickup_only.json()["weight"] == 1.0
    assert pickup_only.json()["sender_reference"] == "operator"
    assert pickup_only.json()["destination"] == {"x": 2, "y": 2}

    second = client.post(
        "/warehouses",
        json={"name": "Second warehouse", "width": 5, "height": 5},
    )
    assert second.status_code == 201
    warehouse_ids = {item["id"] for item in client.get("/warehouses").json()}
    assert {first_id, second.json()["id"]}.issubset(warehouse_ids)


def test_low_battery_uses_reachable_station_and_caps_charge(tmp_path: Path):
    client = make_client(tmp_path)
    warehouse = client.post(
        "/warehouses",
        json={"name": "Charging recovery", "width": 6, "height": 6, "charge_target_percent": 80},
    ).json()
    warehouse_id = warehouse["id"]
    robot = client.post(
        f"/warehouses/{warehouse_id}/robots",
        json={
            "name": "R-low",
            "location": {"x": 0, "y": 0},
            "battery_level": 5,
        },
    ).json()
    station = client.post(
        f"/warehouses/{warehouse_id}/charging-stations",
        json={"name": "CHG-near", "location": {"x": 0, "y": 1}},
    )
    assert station.status_code == 201
    package = client.post(
        f"/warehouses/{warehouse_id}/packages",
        json={
            "reference": "PKG-CHARGE",
            "weight": 1,
            "pickup_location": {"x": 1, "y": 0},
            "destination": {"x": 2, "y": 0},
            "sender_reference": "operator",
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
    instruction = "Deliver package PKG-CHARGE to (2, 0)"
    planned = client.post(
        "/planning/mission",
        json={
            "warehouse_id": warehouse_id,
            "mission_id": mission["id"],
            "instruction": instruction,
        },
    ).json()
    assert planned["status"] == "READY"
    assert planned["plan"]["actions"][0]["action_type"] == "CHARGE"

    step_one = client.post(
        "/simulation/step",
        json={
            "warehouse_id": warehouse_id,
            "mission_id": mission["id"],
            "robot_id": robot["id"],
            "plan_version_id": planned["plan_version_id"],
        },
    ).json()
    assert step_one["status"] == "MOVED"
    assert step_one["robot"]["location"] == {"x": 0, "y": 1}

    step_two = client.post(
        "/simulation/step",
        json={
            "warehouse_id": warehouse_id,
            "mission_id": mission["id"],
            "robot_id": robot["id"],
            "plan_version_id": step_one["plan_version_id"],
        },
    ).json()
    assert step_two["robot"]["status"] == "CHARGING"

    step_three = client.post(
        "/simulation/step",
        json={
            "warehouse_id": warehouse_id,
            "mission_id": mission["id"],
            "robot_id": robot["id"],
            "plan_version_id": step_two["plan_version_id"],
        },
    ).json()
    assert step_three["robot"]["battery_level"] == 80
    assert "capped at 80%" in step_three["message"]


def test_remaining_route_inserts_charge_after_pickup_without_repeating_it(tmp_path: Path):
    client = make_client(tmp_path)
    warehouse = client.post(
        "/warehouses",
        json={"name": "Mid mission charge", "width": 6, "height": 6},
    ).json()
    warehouse_id = warehouse["id"]
    robot = client.post(
        f"/warehouses/{warehouse_id}/robots",
        json={
            "name": "R-mid",
            "location": {"x": 0, "y": 0},
            "battery_level": 25,
            "energy_per_cell": 10,
        },
    ).json()
    station = client.post(
        f"/warehouses/{warehouse_id}/charging-stations",
        json={"name": "CHG-mid", "location": {"x": 1, "y": 0}},
    )
    assert station.status_code == 201
    package = client.post(
        f"/warehouses/{warehouse_id}/packages",
        json={
            "reference": "PKG-MID-CHARGE",
            "weight": 1,
            "pickup_location": {"x": 0, "y": 0},
            "destination": {"x": 2, "y": 0},
            "sender_reference": "operator",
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
    planned = client.post(
        "/planning/mission",
        json={
            "warehouse_id": warehouse_id,
            "mission_id": mission["id"],
            "instruction": "Deliver package PKG-MID-CHARGE to (2, 0)",
        },
    ).json()
    assert planned["status"] == "READY"

    picked_up = client.post(
        "/simulation/step",
        json={
            "warehouse_id": warehouse_id,
            "mission_id": mission["id"],
            "robot_id": robot["id"],
            "plan_version_id": planned["plan_version_id"],
        },
    ).json()
    assert picked_up["status"] == "EVENT_RECORDED"
    assert picked_up["robot"]["current_load"] == 1

    battery_event = client.post(
        f"/warehouses/{warehouse_id}/dynamic-events",
        json={
            "event_type": "BATTERY_CHANGED",
            "robot_id": robot["id"],
            "details": {"battery_level": 10},
        },
    )
    assert battery_event.status_code == 201

    diverted = client.post(
        "/simulation/step",
        json={
            "warehouse_id": warehouse_id,
            "mission_id": mission["id"],
            "robot_id": robot["id"],
            "plan_version_id": picked_up["plan_version_id"],
        },
    ).json()
    assert diverted["status"] == "MOVED"
    assert diverted["robot"]["location"] == {"x": 1, "y": 0}
    assert diverted["plan_version_id"] != planned["plan_version_id"]

    charging_started = client.post(
        "/simulation/step",
        json={
            "warehouse_id": warehouse_id,
            "mission_id": mission["id"],
            "robot_id": robot["id"],
            "plan_version_id": diverted["plan_version_id"],
        },
    ).json()
    assert charging_started["robot"]["status"] == "CHARGING"

    charged = client.post(
        "/simulation/step",
        json={
            "warehouse_id": warehouse_id,
            "mission_id": mission["id"],
            "robot_id": robot["id"],
            "plan_version_id": charging_started["plan_version_id"],
        },
    ).json()
    assert charged["robot"]["battery_level"] == 100

    continued = client.post(
        "/simulation/step",
        json={
            "warehouse_id": warehouse_id,
            "mission_id": mission["id"],
            "robot_id": robot["id"],
            "plan_version_id": charged["plan_version_id"],
        },
    ).json()
    assert continued["status"] == "MOVED"
    assert continued["robot"]["location"] == {"x": 2, "y": 0}

    versions = client.get(f"/missions/{mission['id']}/plan-versions").json()
    inserted = next(item for item in versions if item["id"] == diverted["plan_version_id"])
    assert [action["action_type"] for action in inserted["plan"]["actions"]] == [
        "CHARGE",
        "MOVE",
        "DROPOFF",
    ]


def test_reset_restores_robot_package_and_temporary_map_state(tmp_path: Path):
    client = make_client(tmp_path)
    warehouse = client.post(
        "/warehouses",
        json={"name": "Resettable warehouse", "width": 6, "height": 6},
    ).json()
    warehouse_id = warehouse["id"]
    robot = client.post(
        f"/warehouses/{warehouse_id}/robots",
        json={"name": "R-reset", "location": {"x": 1, "y": 1}, "battery_level": 55},
    ).json()
    package = client.post(
        f"/warehouses/{warehouse_id}/packages",
        json={
            "reference": "PKG-RESET",
            "weight": 1,
            "pickup_location": {"x": 0, "y": 0},
            "destination": {"x": 5, "y": 5},
            "sender_reference": "operator",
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
    assert client.post(
        f"/warehouses/{warehouse_id}/dynamic-events",
        json={
            "event_type": "BATTERY_CHANGED",
            "robot_id": robot["id"],
            "location": {"x": 4, "y": 4},
            "details": {"battery_level": 12},
        },
    ).status_code == 201
    assert client.post(
        f"/warehouses/{warehouse_id}/dynamic-events",
        json={"event_type": "OBSTACLE_ADDED", "location": {"x": 2, "y": 2}},
    ).status_code == 201

    reset = client.post(f"/warehouses/{warehouse_id}/reset")
    assert reset.status_code == 200
    assert reset.json()["robots_reset"] == 1
    state = client.get(f"/warehouses/{warehouse_id}/state").json()
    assert state["robots"][0]["location"] == {"x": 1, "y": 1}
    assert state["robots"][0]["battery_level"] == 100
    assert state["robots"][0]["status"] == "AVAILABLE"
    assert state["packages"][0]["status"] == "READY"
    assert state["active_missions"][0]["status"] == "CREATED"
    assert state["active_missions"][0]["assigned_robot_id"] is None
    reset_cell = next(cell for cell in state["cells"] if cell["x"] == 2 and cell["y"] == 2)
    assert reset_cell["blocked"] is False


def test_simulation_tick_advances_multiple_missions_together(tmp_path: Path):
    client = make_client(tmp_path)
    warehouse = client.post(
        "/warehouses",
        json={"name": "Multi robot tick", "width": 8, "height": 8},
    ).json()
    warehouse_id = warehouse["id"]
    robots = [
        client.post(
            f"/warehouses/{warehouse_id}/robots",
            json={"name": "R-one", "location": {"x": 0, "y": 0}},
        ).json(),
        client.post(
            f"/warehouses/{warehouse_id}/robots",
            json={"name": "R-two", "location": {"x": 0, "y": 1}},
        ).json(),
    ]
    missions = []
    for index, robot in enumerate(robots, start=1):
        package = client.post(
            f"/warehouses/{warehouse_id}/packages",
            json={
                "reference": f"PKG-TICK-{index}",
                "weight": 1,
                "pickup_location": {"x": 1, "y": index - 1},
                "destination": {"x": 4, "y": index - 1},
                "sender_reference": "operator",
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
        planned = client.post(
            "/planning/mission",
            json={
                "warehouse_id": warehouse_id,
                "mission_id": mission["id"],
                "instruction": f"Deliver package PKG-TICK-{index} to (4, {index - 1})",
            },
        ).json()
        assert planned["status"] == "READY"
        missions.append(mission["id"])

    tick = client.post(
        "/simulation/tick",
        json={"warehouse_id": warehouse_id, "mission_ids": missions},
    )
    assert tick.status_code == 200
    result = tick.json()
    assert len(result["results"]) == 2
    assert {item["status"] for item in result["results"]} == {"MOVED"}
    assert {item["robot"]["location"]["x"] for item in result["results"]} == {1}
