from app.reservations import ReservationTable, time_expanded_a_star


def test_reservation_table_rejects_vertex_and_edge_swap_conflicts():
    table = ReservationTable(horizon=4)
    table.reserve_start("robot-a", (0, 0))
    table.reserve_start("robot-b", (1, 0))
    assert table.reserve_path("robot-a", [(0, 0), (1, 0)])
    assert table.owner_at(1, (1, 0)) == "robot-a"
    assert not table.reserve_path("robot-b", [(1, 0), (0, 0)])


def test_time_expanded_astar_uses_a_safe_detour_after_reservation():
    snapshot = {
        "warehouse": {"width": 3, "height": 3},
        "cells": [
            {"x": x, "y": y, "blocked": False, "restricted": False}
            for x in range(3)
            for y in range(3)
        ],
        "robots": [],
    }
    table = ReservationTable(horizon=5)
    table.reserve_start("robot-a", (0, 0))
    table.reserve_start("robot-b", (1, 0))
    assert table.reserve_path("robot-a", [(0, 0), (1, 0)])
    path = time_expanded_a_star(snapshot, (1, 0), (0, 0), "robot-b", table)
    assert path is not None
    assert path.cells[1] != (0, 0)
    for time_step, cell in enumerate(path.cells[1:], start=1):
        assert table.owner_at(time_step, cell) in (None, "robot-b")
