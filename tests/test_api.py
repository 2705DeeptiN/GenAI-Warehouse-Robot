from pathlib import Path

from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app


def make_client(tmp_path: Path) -> TestClient:
    settings = Settings(
        database_url=f"sqlite:///{tmp_path / 'test.db'}",
        planner_mode="test",
        rag_index_path=str(tmp_path / "warehouse.faiss"),
    )
    return TestClient(create_app(settings))


def create_fixture(client: TestClient) -> tuple[str, str, str]:
    warehouse = client.post(
        "/warehouses", json={"name": "Test Warehouse", "width": 10, "height": 10}
    ).json()
    robot = client.post(
        f"/warehouses/{warehouse['id']}/robots",
        json={"name": "R-TEST", "location": {"x": 0, "y": 0}},
    ).json()
    package = client.post(
        f"/warehouses/{warehouse['id']}/packages",
        json={
            "reference": "PKG-TEST",
            "weight": 1.0,
            "pickup_location": {"x": 1, "y": 1},
            "destination": {"x": 8, "y": 8},
            "sender_reference": "sender",
        },
    ).json()
    return warehouse["id"], robot["id"], package["id"]


def test_delivery_requires_arrival_and_dropoff(tmp_path: Path):
    client = make_client(tmp_path)
    warehouse_id, robot_id, package_id = create_fixture(client)
    mission = client.post(
        f"/warehouses/{warehouse_id}/missions", json={"package_id": package_id}
    ).json()
    mission_id = mission["id"]
    assert client.post(f"/missions/{mission_id}/assign", json={"robot_id": robot_id}).status_code == 201

    early_dropoff = client.post(
        f"/missions/{mission_id}/execution-events",
        json={
            "robot_id": robot_id,
            "event_type": "DROPOFF_SUCCESS",
            "location": {"x": 8, "y": 8},
        },
    )
    assert early_dropoff.status_code == 409

    assert client.post(
        f"/missions/{mission_id}/execution-events",
        json={
            "robot_id": robot_id,
            "event_type": "PICKUP_SUCCESS",
            "location": {"x": 1, "y": 1},
        },
    ).status_code == 201
    assert client.post(
        f"/missions/{mission_id}/execution-events",
        json={
            "robot_id": robot_id,
            "event_type": "MOVE_PROGRESS",
            "location": {"x": 8, "y": 8},
        },
    ).status_code == 201
    assert client.post(
        f"/missions/{mission_id}/execution-events",
        json={
            "robot_id": robot_id,
            "event_type": "ARRIVED_DESTINATION",
            "location": {"x": 8, "y": 8},
        },
    ).status_code == 201
    delivered = client.post(
        f"/missions/{mission_id}/execution-events",
        json={
            "robot_id": robot_id,
            "event_type": "DROPOFF_SUCCESS",
            "location": {"x": 8, "y": 8},
        },
    )
    assert delivered.status_code == 201
    assert client.get(f"/missions/{mission_id}/status").json()["status"] == "DELIVERED"

    tracking = client.get(f"/missions/{mission_id}/tracking").json()
    assert [item["status"] for item in tracking][-1] == "DELIVERED"


def test_state_version_is_monotonic_and_dynamic_events_are_authoritative(tmp_path: Path):
    client = make_client(tmp_path)
    warehouse_id, _robot_id, _package_id = create_fixture(client)
    initial = client.get(f"/warehouses/{warehouse_id}/state").json()["warehouse"]["state_version"]
    event = client.post(
        f"/warehouses/{warehouse_id}/dynamic-events",
        json={
            "event_type": "OBSTACLE_ADDED",
            "location": {"x": 4, "y": 4},
            "details": {"reason": "test"},
        },
    )
    assert event.status_code == 201
    after = client.get(f"/warehouses/{warehouse_id}/state").json()
    assert after["warehouse"]["state_version"] > initial
    assert next(cell for cell in after["cells"] if cell["x"] == 4 and cell["y"] == 4)["blocked"] is True


def test_delete_warehouse_removes_saved_scenario_and_mission_records(tmp_path: Path):
    client = make_client(tmp_path)
    warehouse_id, robot_id, package_id = create_fixture(client)
    mission = client.post(
        f"/warehouses/{warehouse_id}/missions", json={"package_id": package_id}
    ).json()
    assert client.post(
        f"/missions/{mission['id']}/assign", json={"robot_id": robot_id}
    ).status_code == 201

    deleted = client.delete(f"/warehouses/{warehouse_id}")

    assert deleted.status_code == 200
    assert deleted.json()["warehouse_id"] == warehouse_id
    assert client.get("/warehouses").json() == []
    assert client.get(f"/warehouses/{warehouse_id}/state").status_code == 404


def test_planning_uses_existing_state_persists_plan_and_does_not_execute(tmp_path: Path):
    client = make_client(tmp_path)
    warehouse_id, robot_id, package_id = create_fixture(client)
    response = client.post(
        "/planning/mission",
        json={
            "warehouse_id": warehouse_id,
            "instruction": f"Deliver package PKG-TEST to (8, 8) using robot {robot_id}",
        },
    )
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "READY"
    assert body["plan_version_id"]
    assert [action["action_type"] for action in body["plan"]["actions"]] == [
        "PICKUP",
        "MOVE",
        "DROPOFF",
    ]
    assert body["plan"]["route_feasibility"] == "UNVERIFIED"
    assert body["plan"]["execution_status"] == "NOT_EXECUTED"
    assert any(document["document_type"] == "policy" for document in body["retrieved_rules"])
    assert client.get(f"/missions/{body['mission_id']}/status").json()["status"] == "CREATED"
    context = client.get(f"/missions/{body['mission_id']}/context")
    assert context.status_code == 200
    assert context.json()["retrieved_policies"]
    assert context.json()["live_state"]["warehouse"]["state_version"] >= body["plan"]["state_version"]

    missing = client.post(
        "/planning/mission",
        json={"warehouse_id": warehouse_id, "instruction": "Deliver package DOES-NOT-EXIST to (2, 2)"},
    )
    assert missing.status_code == 200
    assert missing.json()["status"] == "CONTRADICTION"
    assert package_id not in str(missing.json().get("plan"))


def test_planning_uses_selected_package_without_putting_its_name_in_instruction(tmp_path: Path):
    client = make_client(tmp_path)
    warehouse_id, robot_id, package_id = create_fixture(client)
    response = client.post(
        "/planning/mission",
        json={
            "warehouse_id": warehouse_id,
            "instruction": "Please deliver the selected package to my friend at (8, 8).",
            "package_id": package_id,
            "robot_id": robot_id,
        },
    )
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "READY"
    assert body["extracted_intent"]["package_id"] == package_id
    assert body["extracted_intent"]["robot_id"] == robot_id
    assert body["plan"]["actions"][0]["package_id"] == package_id


def test_policy_retrieval_returns_relevant_sources_and_separates_live_state(tmp_path: Path):
    client = make_client(tmp_path)
    warehouse_id, _robot_id, _package_id = create_fixture(client)
    obstacle = client.post(
        f"/warehouses/{warehouse_id}/dynamic-events",
        json={
            "event_type": "OBSTACLE_ADDED",
            "location": {"x": 4, "y": 4},
            "details": {"reason": "temporary safety restriction"},
        },
    )
    assert obstacle.status_code == 201

    policies = client.get(f"/warehouses/{warehouse_id}/policies")
    assert policies.status_code == 200
    priority = next(item for item in policies.json() if item["category"] == "priority")
    assert priority["policy_id"]
    assert priority["version"] == 1
    assert "urgent" in priority["content"].lower()

    retrieval = client.post(
        f"/warehouses/{warehouse_id}/retrieval",
        json={"query": "urgent critical delivery priority safety restrictions", "top_k": 8},
    )
    assert retrieval.status_code == 200
    body = retrieval.json()
    assert body["status"] == "MATCHED"
    assert any(
        item["source_policy_id"] == priority["policy_id"]
        and item["category"] == "priority"
        and item["score"] > 0
        for item in body["results"]
    )
    assert all(item["source_policy_id"] for item in body["results"] if item["document_type"] == "policy")
    assert any(
        item["document_type"] == "live_state"
        and item["source_policy_id"] is None
        and item["metadata"]["authoritative"] is True
        for item in body["candidates"]
    )

    irrelevant = client.post(
        f"/warehouses/{warehouse_id}/retrieval",
        json={"query": "xylophone nebulous quartz", "top_k": 5},
    )
    assert irrelevant.status_code == 200
    assert irrelevant.json()["status"] == "NO_RELEVANT_RESULTS"
    assert irrelevant.json()["results"] == []


def test_policy_update_invalidates_and_rebuilds_index(tmp_path: Path):
    client = make_client(tmp_path)
    warehouse_id, _robot_id, _package_id = create_fixture(client)
    created = client.post(
        f"/warehouses/{warehouse_id}/policies",
        json={
            "policy_key": "forklift-crossing",
            "title": "Forklift crossing",
            "category": "safety",
            "content": "Forklift pedestrian crossing requires an operator signal.",
            "metadata": {"requires_signal": True},
        },
    )
    assert created.status_code == 201
    policy = created.json()
    first = client.post(
        f"/warehouses/{warehouse_id}/retrieval",
        json={"query": "forklift pedestrian crossing operator signal", "top_k": 3},
    ).json()
    assert any(item["source_policy_id"] == policy["policy_id"] for item in first["results"])

    updated = client.put(
        f"/warehouses/{warehouse_id}/policies/{policy['policy_id']}",
        json={
            "content": "Forklift pedestrian crossing requires two operator signals and a full stop.",
            "version": 2,
        },
    )
    assert updated.status_code == 200
    assert updated.json()["version"] == 2
    second = client.post(
        f"/warehouses/{warehouse_id}/retrieval",
        json={"query": "forklift two operator signals full stop", "top_k": 3},
    ).json()
    assert second["index_version"] > first["index_version"]
    result = next(item for item in second["results"] if item["source_policy_id"] == policy["policy_id"])
    assert "two operator signals" in result["content"]


def test_urgent_planning_selects_highest_battery_available_robot(tmp_path: Path):
    client = make_client(tmp_path)
    warehouse = client.post(
        "/warehouses", json={"name": "Urgent warehouse", "width": 10, "height": 10}
    ).json()
    warehouse_id = warehouse["id"]
    low = client.post(
        f"/warehouses/{warehouse_id}/robots",
        json={"name": "R-low", "location": {"x": 0, "y": 0}, "battery_level": 40},
    ).json()
    high = client.post(
        f"/warehouses/{warehouse_id}/robots",
        json={"name": "R-high", "location": {"x": 1, "y": 0}, "battery_level": 90},
    ).json()
    package = client.post(
        f"/warehouses/{warehouse_id}/packages",
        json={
            "reference": "PKG-URGENT",
            "pickup_location": {"x": 2, "y": 0},
            "destination": {"x": 8, "y": 8},
        },
    ).json()

    response = client.post(
        "/planning/mission",
        json={
            "warehouse_id": warehouse_id,
            "instruction": "Please deliver the selected package urgently to my friend at (8, 8).",
            "package_id": package["id"],
            "priority": 10,
        },
    )

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "READY"
    assert body["extracted_intent"]["priority"] == 10
    assert body["plan"]["robot_id"] == high["id"]
    assert body["plan"]["robot_id"] != low["id"]


def test_replanning_updates_pre_pickup_destination_without_dropoff_mismatch(tmp_path: Path):
    client = make_client(tmp_path)
    warehouse_id, robot_id, package_id = create_fixture(client)
    first = client.post(
        "/planning/mission",
        json={
            "warehouse_id": warehouse_id,
            "instruction": "Please deliver the selected package to (6, 6).",
            "package_id": package_id,
            "robot_id": robot_id,
        },
    ).json()
    assert first["status"] == "READY"
    mission_id = first["mission_id"]
    assert client.post(
        f"/missions/{mission_id}/assign", json={"robot_id": robot_id}
    ).status_code == 201

    revised = client.post(
        "/planning/mission",
        json={
            "warehouse_id": warehouse_id,
            "mission_id": mission_id,
            "instruction": "Please deliver the selected package to (7, 7).",
            "package_id": package_id,
            "robot_id": robot_id,
        },
    )

    assert revised.status_code == 200
    body = revised.json()
    assert body["status"] == "READY"
    assert body["plan"]["actions"][-1]["location"] == {"x": 7, "y": 7}
    mission = client.get(f"/missions/{mission_id}").json()
    assert mission["destination"] == {"x": 7, "y": 7}
