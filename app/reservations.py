"""Time-dependent cell and edge reservations for synchronous simulator ticks.

The simulator is software-only: a tick plans paths from one authoritative snapshot,
reserves cells at each future time step, then applies the first safe movement for
each robot. It does not imply hardware-level simultaneous actuation.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from heapq import heappop, heappush
from itertools import count
from typing import Iterable

from app.pathfinding import Coordinate, _cell


@dataclass(frozen=True)
class TimedPath:
    robot_id: str
    cells: tuple[Coordinate, ...]
    cost: float

    @property
    def next_cell(self) -> Coordinate:
        return self.cells[1] if len(self.cells) > 1 else self.cells[0]


@dataclass
class ReservationTable:
    """Reservations keyed by discrete simulator time, including directed edges."""

    horizon: int
    cells: dict[tuple[int, Coordinate], str] = field(default_factory=dict)
    edges: dict[tuple[int, Coordinate, Coordinate], str] = field(default_factory=dict)

    def owner_at(self, time_step: int, cell: Coordinate) -> str | None:
        return self.cells.get((time_step, cell))

    def reserve_start(self, robot_id: str, cell: Coordinate) -> None:
        self.cells[(0, cell)] = robot_id

    def reserve_stationary(self, robot_id: str, cell: Coordinate) -> None:
        self.reserve_start(robot_id, cell)
        for time_step in range(1, self.horizon + 1):
            self.cells[(time_step, cell)] = robot_id
            self.edges[(time_step, cell, cell)] = robot_id

    def can_step(
        self,
        robot_id: str,
        origin: Coordinate,
        destination: Coordinate,
        time_step: int,
    ) -> bool:
        owner = self.owner_at(time_step, destination)
        if owner is not None and owner != robot_id:
            return False
        opposite_owner = self.edges.get((time_step, destination, origin))
        return opposite_owner is None or opposite_owner == robot_id

    def can_reserve_path(self, robot_id: str, cells: Iterable[Coordinate]) -> bool:
        path = tuple(cells)
        if not path or len(path) - 1 > self.horizon:
            return False
        previous = path[0]
        for time_step in range(1, self.horizon + 1):
            current = path[min(time_step, len(path) - 1)]
            if not self.can_step(robot_id, previous, current, time_step):
                return False
            previous = current
        return True

    def reserve_path(self, robot_id: str, cells: Iterable[Coordinate]) -> bool:
        path = tuple(cells)
        if not self.can_reserve_path(robot_id, path):
            return False
        self.reserve_start(robot_id, path[0])
        previous = path[0]
        for time_step in range(1, self.horizon + 1):
            current = path[min(time_step, len(path) - 1)]
            self.cells[(time_step, current)] = robot_id
            self.edges[(time_step, previous, current)] = robot_id
            previous = current
        return True

    def release_future(self, robot_id: str) -> None:
        self.cells = {
            key: owner
            for key, owner in self.cells.items()
            if owner != robot_id or key[0] == 0
        }
        self.edges = {key: owner for key, owner in self.edges.items() if owner != robot_id}

    def records(self) -> list[dict]:
        records = [
            {"time_step": time_step, "location": cell, "robot_id": robot_id, "kind": "cell"}
            for (time_step, cell), robot_id in sorted(
                self.cells.items(), key=lambda item: (item[0][0], item[0][0], item[0][1])
            )
        ]
        records.extend(
            {
                "time_step": time_step,
                "from_location": origin,
                "location": destination,
                "robot_id": robot_id,
                "kind": "edge",
            }
            for (time_step, origin, destination), robot_id in sorted(
                self.edges.items(), key=lambda item: (item[0][0], item[0][1], item[0][2])
            )
        )
        return records


def time_expanded_a_star(
    snapshot: dict,
    start: Coordinate,
    goal: Coordinate,
    robot_id: str,
    reservations: ReservationTable,
) -> TimedPath | None:
    """Find a route with wait actions that respects future cell and edge claims."""

    width = snapshot["warehouse"]["width"]
    height = snapshot["warehouse"]["height"]

    def walkable(cell: Coordinate) -> bool:
        x, y = cell
        if not (0 <= x < width and 0 <= y < height):
            return False
        details = _cell(snapshot, cell)
        return bool(details) and not details.get("blocked") and not details.get("restricted")

    if not walkable(start) or not walkable(goal):
        return None
    if start == goal:
        return TimedPath(robot_id, (start,), 0.0)

    serial = count()
    start_state = (start[0], start[1], 0)
    frontier: list[tuple[int, int, tuple[int, int, int]]] = []
    heappush(frontier, (abs(start[0] - goal[0]) + abs(start[1] - goal[1]), next(serial), start_state))
    came_from: dict[tuple[int, int, int], tuple[int, int, int] | None] = {start_state: None}
    costs = {start_state: 0}
    goal_state = None
    directions = ((1, 0), (0, 1), (-1, 0), (0, -1), (0, 0))

    while frontier:
        _priority, _tie_break, state = heappop(frontier)
        x, y, time_step = state
        current = (x, y)
        if current == goal:
            goal_state = state
            break
        if time_step >= reservations.horizon:
            continue
        next_time = time_step + 1
        for dx, dy in directions:
            neighbor = (x + dx, y + dy)
            if not walkable(neighbor):
                continue
            if not reservations.can_step(robot_id, current, neighbor, next_time):
                continue
            next_state = (neighbor[0], neighbor[1], next_time)
            next_cost = costs[state] + 1
            if next_cost >= costs.get(next_state, 10**12):
                continue
            costs[next_state] = next_cost
            came_from[next_state] = state
            heuristic = abs(neighbor[0] - goal[0]) + abs(neighbor[1] - goal[1])
            heappush(frontier, (next_cost + heuristic, next(serial), next_state))

    if goal_state is None:
        return None
    reversed_cells: list[Coordinate] = []
    cursor = goal_state
    while cursor is not None:
        reversed_cells.append((cursor[0], cursor[1]))
        cursor = came_from[cursor]
    reversed_cells.reverse()
    return TimedPath(robot_id, tuple(reversed_cells), float(costs[goal_state]))
