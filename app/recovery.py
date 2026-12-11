import asyncio
import json
import time
from dataclasses import dataclass
from typing import Any

from sqlalchemy.orm import Session

from app import models
from app.config import Settings
from app.constraints import ConstraintEngine
from app.pathfinding import a_star, is_path_valid, ranked_route_candidates
from app.rag import RAGError, WarehouseRAG
from app.schemas import (
    ActionType,
    ConstraintValidationResult,
    ConstraintViolation,
    Location,
    Plan,
    PlanAction,
    RecoveryRequest,
    RecoveryResponse,
    RouteCandidateRead,
)
from app.state import DomainError, WarehouseStateManager


class RecoveryError(Exception):
    def __init__(self, message: str, status_code: int = 409):
        super().__init__(message)
        self.message = message
        self.status_code = status_code


@dataclass
class LocalRecoveryResult:
    status: str
    message: str
    mission_id: str
    robot_id: str | None
    old_environment_version: int
    new_environment_version: int
    strategy: str
    plan: Plan | None
    plan_version_id: str | None
    validation: ConstraintValidationResult | None
    violations: list[ConstraintViolation]
    original_route: list[Location]
    new_route: list[Location]
    additional_path_cost: float
    route_candidates: list[RouteCandidateRead]


class MissionRecoveryService:
    """Hierarchical recovery: repair locally first, revise the mission only when needed."""

    def __init__(
        self,
        settings: Settings,
        state: WarehouseStateManager,
        constraints: ConstraintEngine,
        rag: WarehouseRAG,
    ):
        self.settings = settings
        self.state = state
        self.constraints = constraints
        self.rag = rag

    @staticmethod
    def _location_list(value: list[dict[str, int]] | list[Location]) -> list[Location]:
        return [
            item if isinstance(item, Location) else Location(x=item["x"], y=item["y"])
            for item in value
        ]

    @staticmethod
    def _route_cost(route: list[Location]) -> float:
        return float(max(0, len(route) - 1))

    @staticmethod
    def _candidate_read(candidate: Any) -> RouteCandidateRead:
        return RouteCandidateRead(
            label=candidate.label,
            path=[Location(x=x, y=y) for x, y in candidate.path],
            cost=candidate.cost,
            energy_cost=candidate.energy_cost,
            turns=candidate.turns,
            clearance_score=candidate.clearance_score,
            risk_penalty=candidate.risk_penalty,
            explored_nodes=candidate.explored_nodes,
            total_score=candidate.total_score,
            selected=candidate.selected,
            selection_reason=candidate.selection_reason,
        )

    def _load_plan(
        self, db: Session, mission: models.Mission, requested_id: str | None
    ) -> tuple[Plan, list[dict[str, Any]]]:
        plan_id = requested_id or mission.current_plan_version_id
        if not plan_id:
            raise RecoveryError("Mission has no persisted plan version", 409)
        plan_version = db.get(models.PlanVersion, plan_id)
        if not plan_version or plan_version.mission_id != mission.id:
            raise RecoveryError("Plan version was not found for this mission", 404)
        return (
            Plan.model_validate(json.loads(plan_version.plan_json)),
            json.loads(plan_version.retrieved_rules_json),
        )

    @staticmethod
    def _target(mission: models.Mission) -> tuple[int, int]:
        if mission.status == "ASSIGNED":
            return mission.pickup_x, mission.pickup_y
        return mission.destination_x, mission.destination_y

    def _remaining_plan(
        self,
        mission: models.Mission,
        robot: dict[str, Any],
        snapshot: dict[str, Any],
        *,
        add_charge: dict[str, Any] | None = None,
        notes: list[str] | None = None,
    ) -> Plan:
        package = next(
            (item for item in snapshot["packages"] if item["id"] == mission.package_id),
            None,
        )
        if not package:
            raise RecoveryError("Mission package is missing from authoritative state", 500)
        actions: list[PlanAction] = []
        if add_charge:
            actions.append(
                PlanAction(
                    action_type=ActionType.CHARGE,
                    station_id=add_charge["id"],
                    location=Location(**add_charge["location"]),
                    reason="Recover battery feasibility before continuing the mission",
                )
            )
        if mission.status == "ASSIGNED":
            actions.append(
                PlanAction(
                    action_type=ActionType.PICKUP,
                    location=Location(**package["pickup_location"]),
                    package_id=package["id"],
                )
            )
        if mission.status in {"ASSIGNED", "PICKUP_CONFIRMED", "IN_TRANSIT"}:
            actions.append(
                PlanAction(
                    action_type=ActionType.MOVE,
                    location=Location(x=mission.destination_x, y=mission.destination_y),
                )
            )
        if mission.status != "DELIVERED":
            actions.append(
                PlanAction(
                    action_type=ActionType.DROPOFF,
                    location=Location(x=mission.destination_x, y=mission.destination_y),
                    package_id=package["id"],
                )
            )
        return Plan(
            mission_id=mission.id,
            state_version=snapshot["warehouse"]["state_version"],
            robot_id=robot["id"],
            actions=actions,
            route_feasibility="UNVERIFIED",
            execution_status="NOT_EXECUTED",
            notes=notes or [],
        )

    def _original_route(
        self, robot: dict[str, Any], snapshot: dict[str, Any], mission: models.Mission
    ) -> list[Location]:
        current = robot["location"]
        route = self._location_list(robot.get("current_path", []))
        current_location = Location(**current)
        if route and route[0] != current_location:
            route.insert(0, current_location)
        if not route:
            target = self._target(mission)
            result = a_star(snapshot, (current["x"], current["y"]), target, robot["id"])
            if result.status == "FOUND":
                return [Location(x=x, y=y) for x, y in result.path]
        return route

    def _candidate_route(
        self, snapshot: dict[str, Any], robot: dict[str, Any], mission: models.Mission
    ) -> tuple[list[Location], str | None, list[RouteCandidateRead]]:
        current = robot["location"]
        target = self._target(mission)
        candidates = ranked_route_candidates(
            snapshot,
            (current["x"], current["y"]),
            target,
            robot["id"],
            energy_per_cell=float(robot.get("energy_per_cell", 1.0)),
        )
        if candidates:
            selected = next((item for item in candidates if item.selected), candidates[0])
            return (
                [Location(x=x, y=y) for x, y in selected.path],
                None,
                [self._candidate_read(item) for item in candidates],
            )
        result = a_star(
            snapshot,
            (current["x"], current["y"]),
            target,
            robot["id"],
        )
        return [], result.reason or "No alternative route exists", []

    @staticmethod
    def _route_changed(original_route: list[Location], new_route: list[Location]) -> bool:
        return [item.model_dump() for item in original_route] != [item.model_dump() for item in new_route]

    def _failure_explanations(
        self,
        violations: list[ConstraintViolation],
        original_route: list[Location],
        new_route: list[Location],
        *,
        message: str,
    ) -> list[dict[str, Any]]:
        explanations: list[dict[str, Any]] = []
        for violation in violations:
            explanations.append({
                "rank": len(explanations) + 1,
                "cause": violation.constraint_type,
                "evidence": violation.reason,
                "location": violation.location.model_dump() if violation.location else None,
            })
        if self._route_changed(original_route, new_route):
            explanations.insert(0, {
                "rank": 1,
                "cause": "PATH_OBSTRUCTION_OR_ROUTE_RISK",
                "evidence": "The persisted route changed after checking the live warehouse state.",
                "location": new_route[1].model_dump() if len(new_route) > 1 else None,
            })
        if not explanations:
            explanations.append({
                "rank": 1,
                "cause": "NO_ACTIVE_VIOLATION",
                "evidence": message,
                "location": None,
            })
        for index, explanation in enumerate(explanations, 1):
            explanation["rank"] = index
        return explanations

    @staticmethod
    def _recovery_options(
        route_candidates: list[RouteCandidateRead],
        *,
        fallback_strategy: str,
    ) -> list[dict[str, Any]]:
        if route_candidates:
            return [
                {
                    "rank": index + 1,
                    "option": candidate.label,
                    "strategy": "LOCAL_ENERGY_AWARE_ROUTE",
                    "selected": candidate.selected,
                    "path_length": candidate.cost,
                    "energy_cost": candidate.energy_cost,
                    "recovery_cost": candidate.total_score,
                    "reason": candidate.selection_reason,
                }
                for index, candidate in enumerate(route_candidates)
            ]
        return [{
            "rank": 1,
            "option": fallback_strategy,
            "strategy": fallback_strategy,
            "selected": True,
            "path_length": 0.0,
            "energy_cost": 0.0,
            "recovery_cost": 0.0,
            "reason": "No local route candidate was available, so mission-level recovery was evaluated.",
        }]

    def _diagnostics(
        self,
        *,
        message: str,
        violations: list[ConstraintViolation],
        original_route: list[Location],
        new_route: list[Location],
        route_candidates: list[RouteCandidateRead],
        validation: ConstraintValidationResult | None,
        fallback_strategy: str,
    ) -> dict[str, Any]:
        failure_explanations = self._failure_explanations(
            violations, original_route, new_route, message=message
        )
        recovery_options = self._recovery_options(
            route_candidates, fallback_strategy=fallback_strategy
        )
        return {
            "message": message,
            "violations": [item.model_dump() for item in violations],
            "route_candidates": [item.model_dump(mode="json") for item in route_candidates],
            "failure_explanations": failure_explanations,
            "recovery_options": recovery_options,
        }

    def _violation(
        self, constraint_type: str, reason: str, location: tuple[int, int] | None = None
    ) -> ConstraintViolation:
        return ConstraintViolation(
            constraint_type=constraint_type,
            reason=reason,
            location=Location(x=location[0], y=location[1]) if location else None,
        )

    def local_recover(
        self,
        db: Session,
        mission_id: str,
        robot_id: str | None,
        plan_version_id: str | None,
    ) -> LocalRecoveryResult:
        mission = db.get(models.Mission, mission_id)
        if not mission:
            raise RecoveryError("Mission was not found", 404)
        plan, _rules = self._load_plan(db, mission, plan_version_id)
        snapshot = self.state.snapshot(db, mission.warehouse_id)
        selected_id = robot_id or plan.robot_id or mission.assigned_robot_id
        robot = next((item for item in snapshot["robots"] if item["id"] == selected_id), None)
        if not robot:
            violation = self._violation("SAFETY", "No authoritative assigned robot is available")
            self.state.transition_execution_state(db, mission.id, "PAUSED", force=True)
            return LocalRecoveryResult(
                status="LOCAL_FAILED",
                message="Local recovery cannot continue without an assigned robot",
                mission_id=mission.id,
                robot_id=selected_id,
                old_environment_version=plan.state_version,
                new_environment_version=snapshot["warehouse"]["state_version"],
                strategy="LOCAL_PATH_RECOVERY",
                plan=None,
                plan_version_id=None,
                validation=None,
                violations=[violation],
                original_route=[],
                new_route=[],
                additional_path_cost=0.0,
                route_candidates=[],
            )

        original_route = self._original_route(robot, snapshot, mission)
        current = robot["location"]
        current_tuple = (current["x"], current["y"])
        route_is_valid = False
        if original_route:
            route_is_valid, _reason = is_path_valid(
                snapshot,
                [(item.x, item.y) for item in original_route],
                robot["id"],
                expected_start=current_tuple,
            )
        candidate_route, route_error, route_candidates = self._candidate_route(snapshot, robot, mission)
        if route_is_valid and candidate_route:
            current_candidate = self._remaining_plan(
                mission,
                robot,
                snapshot,
                notes=["The active route remained valid after the environment update."],
            )
            current_validation = self.constraints.validate_plan(
                db,
                mission.warehouse_id,
                current_candidate,
                mission.id,
                robot["id"],
                expected_state_version=snapshot["warehouse"]["state_version"],
            )
            if current_validation.status == "VALID":
                self.state.transition_execution_state(db, mission.id, "REVALIDATING", force=True)
                self.state.transition_execution_state(db, mission.id, "RESUMED", force=True)
                rebased_plan = current_candidate.model_copy(
                    update={"route_feasibility": "VALID", "execution_status": "READY"}
                )
                rebased_version = self.state.persist_plan(
                    db,
                    mission.id,
                    rebased_plan.model_dump(mode="json"),
                    [],
                    snapshot["warehouse"]["state_version"],
                    created_by="recovery-state-rebase",
                )
                return LocalRecoveryResult(
                    status="NO_CHANGE",
                    message="The active route remains valid after the environment update",
                    mission_id=mission.id,
                    robot_id=robot["id"],
                    old_environment_version=plan.state_version,
                    new_environment_version=snapshot["warehouse"]["state_version"],
                    strategy="NO_CHANGE",
                    plan=rebased_plan,
                    plan_version_id=rebased_version.id,
                    validation=current_validation,
                    violations=[],
                    original_route=original_route,
                    new_route=candidate_route,
                    additional_path_cost=self._route_cost(candidate_route) - self._route_cost(original_route),
                    route_candidates=route_candidates,
                )

        if not candidate_route:
            violation = self._violation(
                "PATH_FEASIBILITY",
                route_error or "The remaining route is blocked",
                self._target(mission),
            )
            self.state.transition_execution_state(db, mission.id, "PAUSED", force=True)
            return LocalRecoveryResult(
                status="LOCAL_FAILED",
                message="No valid local A* route exists from the robot's actual position",
                mission_id=mission.id,
                robot_id=robot["id"],
                old_environment_version=plan.state_version,
                new_environment_version=snapshot["warehouse"]["state_version"],
                strategy="LOCAL_PATH_RECOVERY",
                plan=None,
                plan_version_id=None,
                validation=None,
                violations=[violation],
                original_route=original_route,
                new_route=[],
                additional_path_cost=0.0,
                route_candidates=[],
            )

        candidate = self._remaining_plan(
            mission,
            robot,
            snapshot,
            notes=["Local A* recovery changed the route without invoking the LLM."],
        )
        self.state.transition_execution_state(db, mission.id, "REVALIDATING", force=True)
        validation = self.constraints.validate_plan(
            db,
            mission.warehouse_id,
            candidate,
            mission.id,
            robot["id"],
            expected_state_version=snapshot["warehouse"]["state_version"],
        )
        if validation.status != "VALID":
            self.state.transition_execution_state(db, mission.id, "PAUSED", force=True)
            return LocalRecoveryResult(
                status="LOCAL_FAILED",
                message="An alternative route exists but fails one or more constraints",
                mission_id=mission.id,
                robot_id=robot["id"],
                old_environment_version=plan.state_version,
                new_environment_version=snapshot["warehouse"]["state_version"],
                strategy="LOCAL_PATH_RECOVERY",
                plan=candidate,
                plan_version_id=None,
                validation=validation,
                violations=validation.violations,
                original_route=original_route,
                new_route=candidate_route,
                additional_path_cost=self._route_cost(candidate_route) - self._route_cost(original_route),
                route_candidates=route_candidates,
            )

        candidate.route_feasibility = "VALID"
        candidate.execution_status = "READY"
        plan_version = self.state.persist_plan(
            db,
            mission.id,
            candidate.model_dump(mode="json"),
            [],
            snapshot["warehouse"]["state_version"],
            created_by="recovery-local",
        )
        self.state.transition_execution_state(db, mission.id, "RESUMED", force=True)
        return LocalRecoveryResult(
            status="LOCAL_RECOVERED",
            message="A valid alternative A* route was found and persisted",
            mission_id=mission.id,
            robot_id=robot["id"],
            old_environment_version=plan.state_version,
            new_environment_version=snapshot["warehouse"]["state_version"],
            strategy="LOCAL_PATH_RECOVERY",
            plan=candidate,
            plan_version_id=plan_version.id,
            validation=validation,
            violations=[],
            original_route=original_route,
            new_route=candidate_route,
            additional_path_cost=self._route_cost(candidate_route) - self._route_cost(original_route),
            route_candidates=route_candidates,
        )

    def record_local_result(
        self,
        db: Session,
        result: LocalRecoveryResult,
        *,
        trigger_event_id: str | None = None,
        recovery_time_ms: float = 0.0,
    ) -> models.MissionRecoveryEvent:
        return self.state.create_recovery_event(
            db,
            result.mission_id,
            trigger_event_id=trigger_event_id,
            old_environment_version=result.old_environment_version,
            new_environment_version=result.new_environment_version,
            original_route=[item.model_dump() for item in result.original_route],
            new_route=[item.model_dump() for item in result.new_route],
            violation_type=(result.violations[0].constraint_type if result.violations else "NONE"),
            recovery_strategy=result.strategy,
            llm_invoked=False,
            revision_count=0,
            recovery_time_ms=recovery_time_ms,
            additional_path_cost=result.additional_path_cost,
            final_outcome=("LOCAL_RECOVERED" if result.status == "LOCAL_RECOVERED" else result.status),
            details=self._diagnostics(
                message=result.message,
                violations=result.violations,
                original_route=result.original_route,
                new_route=result.new_route,
                route_candidates=result.route_candidates,
                validation=result.validation,
                fallback_strategy=result.strategy,
            ),
        )

    def _revision_report(
        self,
        mission: models.Mission,
        snapshot: dict[str, Any],
        robot: dict[str, Any] | None,
        plan: Plan,
        rules: list[dict[str, Any]],
        violations: list[ConstraintViolation],
        original_route: list[Location],
    ) -> dict[str, Any]:
        package = next(
            (item for item in snapshot["packages"] if item["id"] == mission.package_id),
            None,
        )
        return {
            "original_mission": {
                "id": mission.id,
                "package_id": mission.package_id,
                "pickup_location": {"x": mission.pickup_x, "y": mission.pickup_y},
                "destination": {"x": mission.destination_x, "y": mission.destination_y},
                "priority": mission.priority,
                "status": mission.status,
                "execution_state": mission.execution_state,
            },
            "current_robot_state": robot or {},
            "package_status": package or {"id": mission.package_id, "status": "MISSING"},
            "retrieved_rules": rules,
            "environment_version": snapshot["warehouse"]["state_version"],
            "existing_plan": plan.model_dump(mode="json"),
            "original_route": [item.model_dump() for item in original_route],
            "exact_violations": [item.model_dump() for item in violations],
            "permitted_actions": [item.value for item in ActionType],
            "requirements": [
                "Return a complete replacement plan using only permitted actions.",
                "Use only authoritative package, robot, station, and location facts.",
                "Do not claim route feasibility; the caller will run A* and constraints.",
                "Return an empty actions list only when no safe plan is possible.",
            ],
        }

    async def _llm_revision(self, report: dict[str, Any]) -> Plan:
        try:
            from openai import AsyncOpenAI
        except ImportError as exc:
            raise RecoveryError("The OpenAI SDK is not installed", 503) from exc
        client = AsyncOpenAI(
            api_key=self.settings.openai_api_key,
            timeout=self.settings.openai_timeout_seconds,
        )
        try:
            response = await asyncio.wait_for(
                client.chat.completions.create(
                    model=self.settings.openai_model,
                    temperature=0,
                    response_format={
                        "type": "json_schema",
                        "json_schema": {
                            "name": "revised_mission_plan",
                            "strict": True,
                            "schema": Plan.model_json_schema(),
                        },
                    },
                    messages=[
                        {
                            "role": "system",
                            "content": (
                                "Revise an autonomous warehouse mission plan. "
                                "Return only a structured plan. Never execute it."
                            ),
                        },
                        {"role": "user", "content": json.dumps(report, default=str)},
                    ],
                ),
                timeout=self.settings.openai_timeout_seconds,
            )
        except asyncio.TimeoutError as exc:
            raise RecoveryError("The GPT-4o recovery revision timed out", 504) from exc
        except Exception as exc:
            raise RecoveryError(f"GPT-4o recovery revision failed: {exc}", 502) from exc
        content = response.choices[0].message.content or "{}"
        try:
            return Plan.model_validate(json.loads(content))
        except (ValueError, TypeError) as exc:
            raise RecoveryError("GPT-4o returned an invalid revised plan", 502) from exc

    def _test_revision(
        self,
        mission: models.Mission,
        snapshot: dict[str, Any],
        robot: dict[str, Any],
        violations: list[ConstraintViolation],
    ) -> Plan:
        unavailable_robot = any(
            item.constraint_type == "SAFETY" and "not operational" in item.reason
            for item in violations
        )
        if unavailable_robot and mission.status == "ASSIGNED":
            alternatives = [
                item
                for item in snapshot["robots"]
                if item["id"] != robot["id"]
                and item["status"] == "AVAILABLE"
                and not item.get("current_mission_id")
            ]
            if alternatives:
                target = mission.pickup_x, mission.pickup_y
                replacement = min(
                    alternatives,
                    key=lambda item: abs(item["location"]["x"] - target[0])
                    + abs(item["location"]["y"] - target[1]),
                )
                return self._remaining_plan(
                    mission,
                    replacement,
                    snapshot,
                    notes=["Deterministic recovery reassigned the mission to another authoritative robot."],
                )
        wants_charge = any(item.constraint_type == "BATTERY" for item in violations)
        station = None
        if wants_charge:
            available = [
                item
                for item in snapshot["charging_stations"]
                if item["status"] == "AVAILABLE" and item["available_slots"] > 0
            ]
            if available:
                current = robot["location"]
                reachable = []
                for candidate in available:
                    route = a_star(
                        snapshot,
                        (current["x"], current["y"]),
                        (candidate["location"]["x"], candidate["location"]["y"]),
                        robot["id"],
                    )
                    if route.status == "FOUND":
                        reachable.append((route.cost, candidate))
                if reachable:
                    station = min(reachable, key=lambda item: item[0])[1]
        return self._remaining_plan(
            mission,
            robot,
            snapshot,
            add_charge=station,
            notes=[
                "Deterministic test-mode revision; real mode sends the full recovery report to GPT-4o.",
                "The revised plan remains unexecuted until A* and all constraints pass.",
            ],
        )

    async def recover(
        self,
        db: Session,
        mission_id: str,
        request: RecoveryRequest,
    ) -> RecoveryResponse:
        started = time.perf_counter()
        mission = db.get(models.Mission, mission_id)
        if not mission:
            raise RecoveryError("Mission was not found", 404)
        plan, rules = self._load_plan(db, mission, request.plan_version_id)
        trigger = db.get(models.DynamicEnvironmentEvent, request.trigger_event_id) if request.trigger_event_id else None
        if request.trigger_event_id and (not trigger or trigger.warehouse_id != mission.warehouse_id):
            raise RecoveryError("The trigger event was not found in this warehouse", 404)
        if not rules and request.use_rag:
            live_snapshot = self.state.snapshot(db, mission.warehouse_id)
            try:
                self.rag.refresh_live_state(db, mission.warehouse_id, live_snapshot)
                retrieval = self.rag.retrieve_with_status(
                    db,
                    mission.warehouse_id,
                    "mission recovery safety battery priority route restrictions",
                )
                rules = [
                    item for item in retrieval["results"] if item["document_type"] == "policy"
                ]
            except RAGError:
                rules = []

        self.state.transition_execution_state(db, mission.id, "REPLANNING", force=True)
        local = self.local_recover(db, mission.id, plan.robot_id, request.plan_version_id)
        if local.status in {"NO_CHANGE", "LOCAL_RECOVERED"}:
            outcome = "NO_CHANGE" if local.status == "NO_CHANGE" else "LOCAL_RECOVERED"
            diagnostics = self._diagnostics(
                message=local.message,
                violations=[],
                original_route=local.original_route,
                new_route=local.new_route,
                route_candidates=local.route_candidates,
                validation=local.validation,
                fallback_strategy=local.strategy,
            )
            event = self.state.create_recovery_event(
                db,
                mission.id,
                trigger_event_id=trigger.id if trigger else None,
                old_environment_version=local.old_environment_version,
                new_environment_version=local.new_environment_version,
                original_route=[item.model_dump() for item in local.original_route],
                new_route=[item.model_dump() for item in local.new_route],
                violation_type="NONE",
                recovery_strategy=local.strategy,
                llm_invoked=False,
                revision_count=0,
                recovery_time_ms=(time.perf_counter() - started) * 1000,
                additional_path_cost=local.additional_path_cost,
                final_outcome=outcome,
                details=diagnostics,
            )
            return RecoveryResponse(
                status=local.status,
                message=local.message,
                mission_id=mission.id,
                robot_id=local.robot_id,
                old_environment_version=local.old_environment_version,
                new_environment_version=local.new_environment_version,
                strategy=local.strategy,
                llm_invoked=False,
                revision_count=0,
                plan_version_id=local.plan_version_id,
                recovery_event_id=event.id,
                original_route=local.original_route,
                new_route=local.new_route,
                route_candidates=local.route_candidates,
                failure_explanations=diagnostics["failure_explanations"],
                recovery_options=diagnostics["recovery_options"],
                violations=[],
                validation=local.validation,
            )

        snapshot = self.state.snapshot(db, mission.warehouse_id)
        robot = next(
            (item for item in snapshot["robots"] if item["id"] == (plan.robot_id or mission.assigned_robot_id)),
            None,
        )
        violations = local.violations or (
            local.validation.violations if local.validation else []
        )
        report = self._revision_report(
            mission, snapshot, robot, plan, rules, violations, local.original_route
        )
        seen_plans: set[str] = set()
        llm_invoked = False
        final_validation = local.validation
        revised_plan: Plan | None = None
        revisions = 0
        for attempt in range(request.max_revision_attempts):
            revisions = attempt + 1
            if self.settings.planner_mode == "real":
                if not self.settings.openai_api_key:
                    raise RecoveryError("OPENAI_API_KEY is required when PLANNER_MODE=real", 503)
                llm_invoked = True
                revised_plan = await self._llm_revision(report)
            else:
                revised_plan = self._test_revision(mission, snapshot, robot, violations) if robot else None
            if revised_plan is None:
                break
            if revised_plan.mission_id != mission.id:
                violations = [
                    self._violation(
                        "ACTION_VALIDITY",
                        "Revised plan mission_id does not match the authoritative mission",
                    )
                ]
                report = self._revision_report(
                    mission, snapshot, robot, plan, rules, violations, local.original_route
                )
                continue
            fingerprint = json.dumps(revised_plan.model_dump(mode="json"), sort_keys=True)
            if fingerprint in seen_plans:
                violations = [
                    *violations,
                    self._violation("ACTION_VALIDITY", "Repeated identical revision detected; stopping the recovery loop")
                ]
                break
            seen_plans.add(fingerprint)
            requested_robot_id = revised_plan.robot_id or mission.assigned_robot_id
            if requested_robot_id and requested_robot_id != mission.assigned_robot_id:
                try:
                    self.state.reassign_robot(db, mission.id, requested_robot_id)
                except DomainError as exc:
                    violations = [self._violation("SAFETY", str(exc))]
                    continue
            snapshot = self.state.snapshot(db, mission.warehouse_id)
            revised_plan.state_version = snapshot["warehouse"]["state_version"]
            revised_plan.mission_id = mission.id
            revised_plan.robot_id = requested_robot_id
            self.state.transition_execution_state(db, mission.id, "REVALIDATING", force=True)
            final_validation = self.constraints.validate_plan(
                db,
                mission.warehouse_id,
                revised_plan,
                mission.id,
                revised_plan.robot_id,
                expected_state_version=snapshot["warehouse"]["state_version"],
            )
            if final_validation.status == "VALID":
                revised_plan.route_feasibility = "VALID"
                revised_plan.execution_status = "READY"
                plan_version = self.state.persist_plan(
                    db,
                    mission.id,
                    revised_plan.model_dump(mode="json"),
                    rules,
                    snapshot["warehouse"]["state_version"],
                    created_by="recovery-llm" if llm_invoked else "recovery-test",
                )
                self.state.transition_execution_state(db, mission.id, "RESUMED", force=True)
                diagnostics = self._diagnostics(
                    message="A revised plan passed Pydantic, A*, and the complete constraint engine",
                    violations=violations,
                    original_route=local.original_route,
                    new_route=local.new_route,
                    route_candidates=local.route_candidates,
                    validation=final_validation,
                    fallback_strategy="MISSION_LLM_REVISION" if llm_invoked else "MISSION_TEST_REVISION",
                )
                diagnostics["validation"] = final_validation.model_dump(mode="json")
                event = self.state.create_recovery_event(
                    db,
                    mission.id,
                    trigger_event_id=trigger.id if trigger else None,
                    old_environment_version=local.old_environment_version,
                    new_environment_version=snapshot["warehouse"]["state_version"],
                    original_route=[item.model_dump() for item in local.original_route],
                    new_route=[item.model_dump() for item in local.new_route],
                    violation_type=violations[0].constraint_type if violations else "UNKNOWN",
                    recovery_strategy="MISSION_LLM_REVISION" if llm_invoked else "MISSION_TEST_REVISION",
                    llm_invoked=llm_invoked,
                    revision_count=revisions,
                    recovery_time_ms=(time.perf_counter() - started) * 1000,
                    additional_path_cost=self._route_cost(local.new_route) - self._route_cost(local.original_route),
                    final_outcome="REVISED",
                    details=diagnostics,
                )
                return RecoveryResponse(
                    status="REVISED",
                    message="A revised plan passed Pydantic, A*, and the complete constraint engine",
                    mission_id=mission.id,
                    robot_id=revised_plan.robot_id,
                    old_environment_version=local.old_environment_version,
                    new_environment_version=snapshot["warehouse"]["state_version"],
                    strategy="MISSION_LLM_REVISION" if llm_invoked else "MISSION_TEST_REVISION",
                    llm_invoked=llm_invoked,
                    revision_count=revisions,
                    plan_version_id=plan_version.id,
                    recovery_event_id=event.id,
                    original_route=local.original_route,
                    new_route=local.new_route,
                    route_candidates=local.route_candidates,
                    failure_explanations=diagnostics["failure_explanations"],
                    recovery_options=diagnostics["recovery_options"],
                    violations=violations,
                    validation=final_validation,
                )
            violations = final_validation.violations
            report = self._revision_report(
                mission,
                snapshot,
                robot,
                revised_plan,
                rules,
                violations,
                local.original_route,
            )

        self.state.transition_execution_state(db, mission.id, "FAILED", force=True)
        outcome = "INFEASIBLE" if not revisions else "RETRY_EXHAUSTED"
        diagnostics = self._diagnostics(
            message="No validated replacement plan exists; the mission was not executed",
            violations=violations,
            original_route=local.original_route,
            new_route=local.new_route,
            route_candidates=local.route_candidates,
            validation=final_validation,
            fallback_strategy="INFEASIBLE" if outcome == "INFEASIBLE" else "BOUNDED_REVISION_EXHAUSTED",
        )
        event = self.state.create_recovery_event(
            db,
            mission.id,
            trigger_event_id=trigger.id if trigger else None,
            old_environment_version=local.old_environment_version,
            new_environment_version=snapshot["warehouse"]["state_version"],
            original_route=[item.model_dump() for item in local.original_route],
            new_route=[item.model_dump() for item in local.new_route],
            violation_type=violations[0].constraint_type if violations else "PATH_FEASIBILITY",
            recovery_strategy="INFEASIBLE" if outcome == "INFEASIBLE" else "BOUNDED_REVISION_EXHAUSTED",
            llm_invoked=llm_invoked,
            revision_count=revisions,
            recovery_time_ms=(time.perf_counter() - started) * 1000,
            additional_path_cost=0.0,
            final_outcome=outcome,
            details=diagnostics,
        )
        return RecoveryResponse(
            status=outcome,
            message="No validated replacement plan exists; the mission was not executed",
            mission_id=mission.id,
            robot_id=plan.robot_id or mission.assigned_robot_id,
            old_environment_version=local.old_environment_version,
            new_environment_version=snapshot["warehouse"]["state_version"],
            strategy="INFEASIBLE" if outcome == "INFEASIBLE" else "BOUNDED_REVISION_EXHAUSTED",
            llm_invoked=llm_invoked,
            revision_count=revisions,
            plan_version_id=None,
            recovery_event_id=event.id,
            original_route=local.original_route,
            new_route=local.new_route,
            route_candidates=local.route_candidates,
            failure_explanations=diagnostics["failure_explanations"],
            recovery_options=diagnostics["recovery_options"],
            violations=violations,
            validation=final_validation,
        )
