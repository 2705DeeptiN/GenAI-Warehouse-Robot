from dataclasses import dataclass
from heapq import heappop, heappush
from itertools import count
from typing import Iterable


Coordinate = tuple[int, int]


@dataclass
class PathResult:
    status: str
    path: list[Coordinate]
    cost: float
    explored_nodes: int
    reason: str | None = None


@dataclass
class RouteCandidate:
    label: str
    path: list[Coordinate]
    cost: float
    energy_cost: float
    turns: int
    clearance_score: float
    risk_penalty: float
    explored_nodes: int
    total_score: float
    selected: bool = False
    selection_reason: str = ""


def _heuristic(left: Coordinate, right: Coordinate) -> int:
    return abs(left[0] - right[0]) + abs(left[1] - right[1])


def _cell(snapshot: dict, coordinate: Coordinate) -> dict:
    cells = snapshot.get("cells_by_coordinate")
    if cells is None:
        cells = {
            (item["x"], item["y"]): item
            for item in snapshot.get("cells", [])
        }
        snapshot["cells_by_coordinate"] = cells
    return cells.get(coordinate, {})


def _occupied(snapshot: dict, robot_id: str | None) -> set[Coordinate]:
    occupied = set()
    for robot in snapshot.get("robots", []):
        if robot["id"] != robot_id:
            location = robot.get("location", {})
            occupied.add((location.get("x"), location.get("y")))
    return occupied


def _walkable(snapshot: dict, coordinate: Coordinate, occupied: set[Coordinate], goal: Coordinate) -> bool:
    width = snapshot["warehouse"]["width"]
    height = snapshot["warehouse"]["height"]
    x, y = coordinate
    if x < 0 or y < 0 or x >= width or y >= height:
        return False
    cell = _cell(snapshot, coordinate)
    if not cell or cell.get("blocked") or cell.get("restricted"):
        return False
    if coordinate in occupied:
        return False
    return True


def a_star(
    snapshot: dict,
    start: Coordinate,
    goal: Coordinate,
    robot_id: str | None = None,
    forbidden_cells: Iterable[Coordinate] = (),
) -> PathResult:
    """Find a four-direction route using A* and a Manhattan heuristic."""
    width = snapshot["warehouse"]["width"]
    height = snapshot["warehouse"]["height"]
    if not (0 <= start[0] < width and 0 <= start[1] < height):
        return PathResult("INVALID_START", [], 0.0, 0, "Start is outside the warehouse grid")
    if not (0 <= goal[0] < width and 0 <= goal[1] < height):
        return PathResult("INVALID_DESTINATION", [], 0.0, 0, "Destination is outside the warehouse grid")
    occupied = _occupied(snapshot, robot_id)
    forbidden = set(forbidden_cells)
    if not _walkable(snapshot, start, occupied, goal):
        return PathResult("INVALID_START", [], 0.0, 0, "Start is blocked, restricted, or occupied")
    if not _walkable(snapshot, goal, occupied, goal):
        return PathResult("INVALID_DESTINATION", [], 0.0, 0, "Destination is blocked, restricted, or occupied")
    if start == goal:
        return PathResult("FOUND", [start], 0.0, 1)

    frontier: list[tuple[int, int, Coordinate]] = []
    sequence = count()
    heappush(frontier, (_heuristic(start, goal), next(sequence), start))
    came_from: dict[Coordinate, Coordinate | None] = {start: None}
    cost_so_far: dict[Coordinate, int] = {start: 0}
    explored = 0
    directions = ((1, 0), (0, 1), (-1, 0), (0, -1))

    while frontier:
        _, _, current = heappop(frontier)
        explored += 1
        if current == goal:
            path = []
            cursor: Coordinate | None = current
            while cursor is not None:
                path.append(cursor)
                cursor = came_from[cursor]
            path.reverse()
            return PathResult("FOUND", path, float(cost_so_far[current]), explored)
        for dx, dy in directions:
            neighbor = (current[0] + dx, current[1] + dy)
            if neighbor in forbidden or not _walkable(snapshot, neighbor, occupied, goal):
                continue
            new_cost = cost_so_far[current] + 1
            if new_cost < cost_so_far.get(neighbor, 10**9):
                cost_so_far[neighbor] = new_cost
                came_from[neighbor] = current
                priority = new_cost + _heuristic(neighbor, goal)
                heappush(frontier, (priority, next(sequence), neighbor))
    return PathResult("NO_PATH", [], 0.0, explored, "No safe four-direction route exists")


def alternative_paths(
    snapshot: dict,
    start: Coordinate,
    goal: Coordinate,
    robot_id: str | None = None,
    limit: int = 2,
) -> list[PathResult]:
    primary = a_star(snapshot, start, goal, robot_id)
    if primary.status != "FOUND" or len(primary.path) < 2:
        return []
    alternatives = []
    for next_cell in primary.path[1 : 1 + limit]:
        candidate = a_star(snapshot, start, goal, robot_id, forbidden_cells={next_cell})
        if candidate.status == "FOUND" and candidate.path != primary.path:
            alternatives.append(candidate)
    return alternatives


def _turn_count(path: list[Coordinate]) -> int:
    if len(path) < 3:
        return 0
    turns = 0
    previous = (path[1][0] - path[0][0], path[1][1] - path[0][1])
    for index in range(2, len(path)):
        current = (path[index][0] - path[index - 1][0], path[index][1] - path[index - 1][1])
        if current != previous:
            turns += 1
        previous = current
    return turns


def _hazard_cells(snapshot: dict, robot_id: str | None) -> set[Coordinate]:
    hazards = {
        (cell["x"], cell["y"])
        for cell in snapshot.get("cells", [])
        if cell.get("blocked") or cell.get("restricted") or cell.get("cell_type") == "shelf"
    }
    hazards.update(_occupied(snapshot, robot_id))
    return hazards


def _clearance_metrics(path: list[Coordinate], hazards: set[Coordinate]) -> tuple[float, float]:
    if not path:
        return 0.0, 0.0
    if not hazards:
        return 99.0, 0.0
    clearances = [
        min(_heuristic(point, hazard) for hazard in hazards)
        for point in path
    ]
    minimum_clearance = float(min(clearances))
    # Staying next to blocked or restricted cells raises recovery risk even when
    # the path is technically valid, so the optimizer prefers routes with space.
    risk_penalty = sum(max(0.0, 3.0 - float(value)) * 0.35 for value in clearances)
    return minimum_clearance, risk_penalty


def ranked_route_candidates(
    snapshot: dict,
    start: Coordinate,
    goal: Coordinate,
    robot_id: str | None = None,
    *,
    energy_per_cell: float = 1.0,
    limit: int = 3,
) -> list[RouteCandidate]:
    """Return candidate routes ranked by energy use, turns, and obstacle clearance."""
    primary = a_star(snapshot, start, goal, robot_id)
    if primary.status != "FOUND":
        return []

    found: dict[tuple[Coordinate, ...], PathResult] = {tuple(primary.path): primary}
    for blocked_cell in primary.path[1:-1]:
        if len(found) >= max(1, limit) * 3:
            break
        candidate = a_star(snapshot, start, goal, robot_id, forbidden_cells={blocked_cell})
        key = tuple(candidate.path)
        if candidate.status == "FOUND" and key not in found:
            found[key] = candidate

    hazards = _hazard_cells(snapshot, robot_id)
    candidates: list[RouteCandidate] = []
    for result in found.values():
        turns = _turn_count(result.path)
        clearance, risk_penalty = _clearance_metrics(result.path, hazards)
        movement_energy = result.cost * energy_per_cell
        turn_energy = turns * energy_per_cell * 0.10
        energy_cost = movement_energy + turn_energy
        total_score = energy_cost + risk_penalty
        candidates.append(
            RouteCandidate(
                label="",
                path=result.path,
                cost=result.cost,
                energy_cost=round(energy_cost, 4),
                turns=turns,
                clearance_score=round(clearance, 4),
                risk_penalty=round(risk_penalty, 4),
                explored_nodes=result.explored_nodes,
                total_score=round(total_score, 4),
            )
        )

    # All candidates are feasible A* routes; prefer the least-energy route first,
    # then use risk and clearance as tie-breakers for the efficient choice.
    candidates.sort(key=lambda item: (item.energy_cost, item.risk_penalty, item.cost, -item.clearance_score))
    selected = candidates[0]
    for index, candidate in enumerate(candidates[:limit]):
        candidate.label = f"Route {chr(ord('A') + index)}"
        candidate.selected = candidate is selected
        candidate.selection_reason = (
            "Selected as the lowest-energy feasible route; risk breaks ties"
            if candidate.selected
            else "Kept as a safe fallback route"
        )
    return candidates[:limit]


def is_path_valid(
    snapshot: dict,
    path: list[Coordinate],
    robot_id: str | None = None,
    expected_start: Coordinate | None = None,
    expected_goal: Coordinate | None = None,
) -> tuple[bool, str | None]:
    if not path:
        return False, "Path is empty"
    if expected_start is not None and path[0] != expected_start:
        return False, "Path does not start at the robot's actual position"
    if expected_goal is not None and path[-1] != expected_goal:
        return False, "Path does not end at the requested destination"
    occupied = _occupied(snapshot, robot_id)
    for index, coordinate in enumerate(path):
        if not _walkable(snapshot, coordinate, occupied, path[-1]):
            return False, f"Path contains an unsafe cell at {coordinate}"
        if index and _heuristic(path[index - 1], coordinate) != 1:
            return False, f"Path contains a non-adjacent movement at index {index}"
    return True, None
