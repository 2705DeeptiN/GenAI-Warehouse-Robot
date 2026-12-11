import asyncio
import json
import re
import time
from typing import Any

from jsonschema import ValidationError as JSONSchemaValidationError
from jsonschema import validate as validate_json
from sqlalchemy.orm import Session

from app.config import Settings
from app import models
from app.operational import LOW_BATTERY_THRESHOLD_PERCENT
from app.pathfinding import a_star
from app.rag import RAGError, WarehouseRAG
from app.schemas import (
    ActionType,
    Location,
    MissionIntent,
    MissionCreate,
    Plan,
    PlanAction,
    PlanningRequest,
    PlanningResponse,
    RetrievedDocument,
)
from app.state import DomainError, WarehouseStateManager


class PlanningError(Exception):
    def __init__(self, message: str, status_code: int = 502):
        super().__init__(message)
        self.message = message
        self.status_code = status_code


class MissionPlanningService:
    def __init__(self, settings: Settings, state: WarehouseStateManager, rag: WarehouseRAG):
        self.settings = settings
        self.state = state
        self.rag = rag

    async def understand(
        self,
        instruction: str,
        snapshot: dict[str, Any],
        retrieved: list[dict[str, Any]],
        retrieval_status: str,
        trace: dict[str, Any] | None = None,
    ) -> MissionIntent:
        started = time.perf_counter()
        if self.settings.planner_mode == "test":
            result = self._test_understanding(instruction, snapshot)
            if trace is not None:
                trace.update(
                    execution_mode="deterministic_test",
                    model=None,
                    actual_output=result.model_dump(mode="json"),
                    schema_valid=True,
                    latency_ms=(time.perf_counter() - started) * 1000,
                )
            return result
        if not self.settings.openai_api_key:
            if trace is not None:
                trace.update(
                    execution_mode="real",
                    model=self.settings.openai_model,
                    error="OPENAI_API_KEY is required when PLANNER_MODE=real",
                    latency_ms=(time.perf_counter() - started) * 1000,
                )
            raise PlanningError("OPENAI_API_KEY is required when PLANNER_MODE=real", 503)
        try:
            result = await self._openai_understanding(
                instruction, snapshot, retrieved, retrieval_status, trace=trace
            )
        except PlanningError as exc:
            if trace is not None:
                trace.setdefault("execution_mode", "real")
                trace.setdefault("model", self.settings.openai_model)
                trace["error"] = exc.message
                trace.setdefault("latency_ms", (time.perf_counter() - started) * 1000)
            raise
        if trace is not None:
            trace["latency_ms"] = (time.perf_counter() - started) * 1000
        return result

    def _test_understanding(self, instruction: str, snapshot: dict[str, Any]) -> MissionIntent:
        lowered = instruction.lower()
        packages = snapshot["packages"]
        robots = snapshot["robots"]
        package_id = None
        package_reference = None
        for package in packages:
            if package["id"].lower() in lowered or package["reference"].lower() in lowered:
                package_id = package["id"]
                package_reference = package["reference"]
                break
        if not package_id:
            reference_match = re.search(r"package\s+([a-z0-9_-]+)", lowered)
            if reference_match:
                candidate = reference_match.group(1)
                if candidate not in {
                    "the",
                    "this",
                    "that",
                    "selected",
                    "it",
                    "to",
                    "at",
                    "for",
                    "urgent",
                    "urgently",
                    "critical",
                    "highest",
                }:
                    package_reference = candidate

        destination = None
        location_patterns = [
            r"(?:to|destination|at)\s*\(?\s*(\d+)\s*[,/]\s*(\d+)\s*\)?",
            r"x\s*[=:]\s*(\d+)\D+y\s*[=:]\s*(\d+)",
        ]
        for pattern in location_patterns:
            match = re.search(pattern, lowered)
            if match:
                destination = Location(x=int(match.group(1)), y=int(match.group(2)))
                break
        robot_id = None
        for robot in robots:
            if robot["id"].lower() in lowered or robot["name"].lower() in lowered:
                robot_id = robot["id"]
                break
        priority = 10 if any(word in lowered for word in ("urgent", "critical", "highest")) else None
        questions = []
        contradictions = []
        if not package_id:
            questions.append("Which existing package reference should be delivered?")
        if not destination:
            questions.append("What warehouse destination coordinates should be used, for example (4, 6)?")
        if package_reference and not any(
            package["reference"].lower() == package_reference.lower() for package in packages
        ):
            contradictions.append(f"Package reference {package_reference!r} is not in authoritative state.")
        if robot_id is None and any(word in lowered for word in ("robot", "bot")):
            questions.append("Which existing robot should be used?")
        return MissionIntent(
            package_id=package_id,
            package_reference=package_reference,
            destination=destination,
            robot_id=robot_id,
            priority=priority,
            constraints=["Do not execute the generated plan.", "Route feasibility remains unverified."],
            clarification_questions=questions,
            contradictions=contradictions,
        )

    async def _openai_understanding(
        self,
        instruction: str,
        snapshot: dict[str, Any],
        retrieved: list[dict[str, Any]],
        retrieval_status: str,
        *,
        trace: dict[str, Any] | None = None,
    ) -> MissionIntent:
        try:
            from openai import AsyncOpenAI
        except ImportError as exc:
            raise PlanningError("The OpenAI SDK is not installed", 503) from exc

        schema = MissionIntent.model_json_schema()
        prompt = {
            "instruction": instruction,
            "retrieval_status": retrieval_status,
            "retrieved_warehouse_policies": retrieved,
            "live_authoritative_state": snapshot,
            "requirements": [
                "Return only JSON matching the schema.",
                "Select package_id, package_reference, and robot_id only from authoritative state.",
                "Do not invent entities or claim route feasibility.",
                "Do not invent warehouse facts when retrieval_status is not MATCHED.",
                "Use clarification_questions for missing information and contradictions for conflicts.",
            ],
        }
        if trace is not None:
            trace.update(
                execution_mode="real",
                model=self.settings.openai_model,
                request_payload=prompt,
            )
        client = AsyncOpenAI(api_key=self.settings.openai_api_key, timeout=self.settings.openai_timeout_seconds)
        try:
            if trace is not None:
                trace["api_call_started"] = True
            response = await asyncio.wait_for(
                client.chat.completions.create(
                    model=self.settings.openai_model,
                    temperature=0,
                    response_format={
                        "type": "json_schema",
                        "json_schema": {
                            "name": "mission_intent",
                            "strict": True,
                            "schema": schema,
                        },
                    },
                    messages=[
                        {
                            "role": "system",
                            "content": "Extract a warehouse mission request. Never execute or plan a route.",
                        },
                        {"role": "user", "content": json.dumps(prompt, default=str)},
                    ],
                ),
                timeout=self.settings.openai_timeout_seconds,
            )
        except asyncio.TimeoutError as exc:
            raise PlanningError("The GPT-4o mission understanding request timed out", 504) from exc
        except Exception as exc:
            raise PlanningError(f"GPT-4o mission understanding failed: {exc}", 502) from exc
        content = response.choices[0].message.content or "{}"
        if trace is not None:
            trace["raw_model_output"] = content
            trace["response_model"] = getattr(response, "model", self.settings.openai_model)
            trace["usage"] = (
                response.usage.model_dump(mode="json")
                if getattr(response, "usage", None)
                else None
            )
        try:
            result = MissionIntent.model_validate(json.loads(content))
        except (ValueError, TypeError) as exc:
            if trace is not None:
                trace["schema_valid"] = False
            raise PlanningError("GPT-4o returned invalid mission JSON", 502) from exc
        if trace is not None:
            trace["schema_valid"] = True
            trace["actual_output"] = result.model_dump(mode="json")
        return result

    def _resolve_package(
        self, intent: MissionIntent, snapshot: dict[str, Any]
    ) -> tuple[dict[str, Any] | None, list[str]]:
        contradictions = list(intent.contradictions)
        packages = snapshot["packages"]
        by_id = {package["id"]: package for package in packages}
        by_reference = {package["reference"].lower(): package for package in packages}
        package = None
        if intent.package_id:
            package = by_id.get(intent.package_id)
            if not package:
                contradictions.append(f"Package id {intent.package_id!r} is not in authoritative state.")
        if intent.package_reference:
            reference_package = by_reference.get(intent.package_reference.lower())
            if not reference_package:
                contradictions.append(
                    f"Package reference {intent.package_reference!r} is not in authoritative state."
                )
            elif package and package["id"] != reference_package["id"]:
                contradictions.append("package_id and package_reference refer to different packages.")
            else:
                package = reference_package
        return package, contradictions

    @staticmethod
    def _apply_selected_context(
        intent: MissionIntent, request: PlanningRequest, snapshot: dict[str, Any]
    ) -> MissionIntent:
        """Bind UI selections to authoritative entities without changing the sentence."""
        updates: dict[str, Any] = {}
        questions = list(intent.clarification_questions)
        contradictions = list(intent.contradictions)

        if request.package_id:
            package = next(
                (item for item in snapshot["packages"] if item["id"] == request.package_id),
                None,
            )
            if not package:
                contradictions.append(
                    f"Selected package id {request.package_id!r} is not in authoritative state."
                )
            else:
                if intent.package_id and intent.package_id != package["id"]:
                    contradictions.append("The selected package conflicts with the interpreted package.")
                if intent.package_reference and intent.package_reference.lower() != package["reference"].lower():
                    contradictions.append("The selected package conflicts with the package named in the instruction.")
                updates.update(package_id=package["id"], package_reference=package["reference"])
                questions = [
                    question
                    for question in questions
                    if "which existing package" not in question.lower()
                ]

        if request.robot_id:
            robot = next(
                (item for item in snapshot["robots"] if item["id"] == request.robot_id),
                None,
            )
            if not robot:
                contradictions.append(
                    f"Selected robot id {request.robot_id!r} is not in authoritative state."
                )
            else:
                if intent.robot_id and intent.robot_id != robot["id"]:
                    contradictions.append("The selected robot conflicts with the interpreted robot.")
                updates["robot_id"] = robot["id"]
                questions = [
                    question
                    for question in questions
                    if "which existing robot" not in question.lower()
                ]

        return intent.model_copy(
            update={
                **updates,
                "clarification_questions": questions,
                "contradictions": contradictions,
            }
        )

    @staticmethod
    def _nearest_reachable_station(
        snapshot: dict[str, Any], robot: dict[str, Any]
    ) -> dict[str, Any] | None:
        current = robot["location"]
        candidates = []
        for station in snapshot["charging_stations"]:
            if station["status"] != "AVAILABLE" or station["available_slots"] <= 0:
                continue
            location = station["location"]
            route = a_star(
                snapshot,
                (current["x"], current["y"]),
                (location["x"], location["y"]),
                robot["id"],
            )
            if route.status == "FOUND":
                candidates.append((route.cost, station))
        return min(candidates, key=lambda item: item[0])[1] if candidates else None

    @staticmethod
    def _highest_battery_available_robot(snapshot: dict[str, Any]) -> dict[str, Any] | None:
        candidates = [
            robot
            for robot in snapshot["robots"]
            if robot["status"] == "AVAILABLE" and not robot.get("current_mission_id")
        ]
        return (
            sorted(
                candidates,
                key=lambda item: (-float(item["battery_level"]), item["id"]),
            )[0]
            if candidates
            else None
        )

    async def plan(
        self,
        db: Session,
        request: PlanningRequest,
        *,
        trace: dict[str, Any] | None = None,
    ) -> PlanningResponse:
        snapshot = self.state.snapshot(db, request.warehouse_id)
        if request.mission_id:
            self.state.transition_execution_state(
                db, request.mission_id, "PLANNING", force=True
            )
        if request.use_rag:
            self.rag.refresh_live_state(db, request.warehouse_id, snapshot)
            try:
                retrieval = self.rag.retrieve_with_status(
                    db,
                    request.warehouse_id,
                    f"{request.instruction}\n{json.dumps(snapshot, sort_keys=True)}",
                )
                retrieved_raw = retrieval["results"]
                policy_raw = [item for item in retrieved_raw if item["document_type"] == "policy"]
                policy_retrieval_status = "MATCHED" if policy_raw else "NO_RELEVANT_RESULTS"
                intent = await self.understand(
                    request.instruction,
                    snapshot,
                    policy_raw,
                    policy_retrieval_status,
                    trace=trace,
                )
            except RAGError as exc:
                raise PlanningError(str(exc), 503) from exc
        else:
            retrieved_raw = []
            policy_raw = []
            policy_retrieval_status = "NO_KNOWLEDGE"
            intent = await self.understand(
                request.instruction,
                snapshot,
                policy_raw,
                policy_retrieval_status,
                trace=trace,
            )

        intent = self._apply_selected_context(intent, request, snapshot)
        if request.priority is not None:
            intent = intent.model_copy(update={"priority": request.priority})

        assigned_robot_id = None
        if request.mission_id:
            existing_mission = db.get(models.Mission, request.mission_id)
            if existing_mission and existing_mission.warehouse_id == request.warehouse_id:
                assigned_robot_id = existing_mission.assigned_robot_id
        if assigned_robot_id:
            intent = intent.model_copy(update={"robot_id": assigned_robot_id})
        elif (intent.priority or 0) >= 8 and not intent.robot_id:
            urgent_robot = self._highest_battery_available_robot(snapshot)
            if urgent_robot:
                intent = intent.model_copy(update={"robot_id": urgent_robot["id"]})
            else:
                intent = intent.model_copy(
                    update={
                        "clarification_questions": [
                            *intent.clarification_questions,
                            "No available robot can be assigned to this urgent mission.",
                        ]
                    }
                )
        package, contradictions = self._resolve_package(intent, snapshot)
        questions = list(intent.clarification_questions)
        if not package and not contradictions:
            questions.append("Which existing package should be used?")
        if not intent.destination:
            questions.append("What destination coordinates should be used?")
        if request.use_rag and policy_retrieval_status != "MATCHED":
            questions.append(
                "No relevant warehouse policy was retrieved; add or clarify the applicable policy before planning."
            )
        if contradictions:
            status = "CONTRADICTION"
        elif questions:
            status = "NEEDS_CLARIFICATION"
        else:
            status = "READY"
        retrieved = [RetrievedDocument.model_validate(item) for item in retrieved_raw]
        if status != "READY":
            if request.mission_id:
                self.state.transition_execution_state(
                    db, request.mission_id, "PAUSED", force=True
                )
            return PlanningResponse(
                status=status,
                mission_id=request.mission_id,
                plan_version_id=None,
                retrieval_status=policy_retrieval_status,
                extracted_intent=intent,
                clarification_questions=sorted(set(questions)),
                contradictions=sorted(set(contradictions)),
                retrieved_rules=retrieved,
            )

        destination = intent.destination
        assert package is not None and destination is not None
        warehouse = snapshot["warehouse"]
        if destination.x >= warehouse["width"] or destination.y >= warehouse["height"]:
            contradictions.append("The requested destination is outside the authoritative warehouse grid.")
        blocked = {(cell["x"], cell["y"]) for cell in snapshot["cells"] if cell["blocked"]}
        if (destination.x, destination.y) in blocked:
            contradictions.append("The requested destination is an authoritative obstacle cell.")
        if contradictions:
            return PlanningResponse(
                status="CONTRADICTION",
                mission_id=request.mission_id,
                plan_version_id=None,
                retrieval_status=policy_retrieval_status,
                extracted_intent=intent,
                clarification_questions=[],
                contradictions=sorted(set(contradictions)),
                retrieved_rules=retrieved,
            )

        if request.mission_id:
            mission_id = request.mission_id
            mission = db.get(models.Mission, mission_id)
            if not mission or mission.warehouse_id != request.warehouse_id:
                raise DomainError("The supplied mission_id was not found in this warehouse", 404)
            if (mission.destination_x, mission.destination_y) != (destination.x, destination.y):
                mission = self.state.update_mission_destination(db, mission.id, destination)
                snapshot = self.state.snapshot(db, request.warehouse_id)
        else:
            created = self.state.create_mission(
                db,
                request.warehouse_id,
                MissionCreate(
                    package_id=package["id"],
                    destination=destination,
                    priority=intent.priority or 0,
                    sender_reference=intent.sender_reference,
                ),
            )
            mission_id = created.id
            self.state.transition_execution_state(db, mission_id, "PLANNING", force=True)
            # Mission creation is an authoritative mutation, so refresh both the live
            # retrieval document and the state version attached to the persisted plan.
            snapshot = self.state.snapshot(db, request.warehouse_id)
            if request.use_rag:
                self.rag.refresh_live_state(db, request.warehouse_id, snapshot)
                retrieval = self.rag.retrieve_with_status(
                    db,
                    request.warehouse_id,
                    f"{request.instruction}\n{json.dumps(snapshot, sort_keys=True)}",
                )
                retrieved_raw = [
                    item for item in retrieval["results"] if item["document_type"] == "policy"
                ]
                retrieved = [RetrievedDocument.model_validate(item) for item in retrieved_raw]
                policy_retrieval_status = "MATCHED" if retrieved_raw else "NO_RELEVANT_RESULTS"

        self.state.transition_execution_state(db, mission_id, "VALIDATING", force=True)
        mission = db.get(models.Mission, mission_id)
        plan = Plan(
            mission_id=mission_id,
            state_version=snapshot["warehouse"]["state_version"],
            robot_id=intent.robot_id or (mission.assigned_robot_id if mission else None),
            actions=[
                PlanAction(
                    action_type=ActionType.PICKUP,
                    location=Location(x=package["pickup_location"]["x"], y=package["pickup_location"]["y"]),
                    package_id=package["id"],
                ),
                PlanAction(action_type=ActionType.MOVE, location=destination),
                PlanAction(
                    action_type=ActionType.DROPOFF,
                    location=destination,
                    package_id=package["id"],
                ),
            ],
            notes=[
                "This plan is advisory and was not executed.",
                "Route feasibility is UNVERIFIED until the Objective 3 validators approve it against the live state.",
            ],
        )
        # Make low-battery recovery visible in the first persisted plan. The
        # station is selected from live state using reachable A* cost.
        selected_robot_id = plan.robot_id or (mission.assigned_robot_id if mission else None)
        selected_robot = next(
            (item for item in snapshot["robots"] if item["id"] == selected_robot_id),
            None,
        )
        if selected_robot and selected_robot["battery_level"] <= LOW_BATTERY_THRESHOLD_PERCENT:
            station = self._nearest_reachable_station(snapshot, selected_robot)
            if station:
                plan = plan.model_copy(
                    update={
                        "actions": [
                            PlanAction(
                                action_type=ActionType.CHARGE,
                                station_id=station["id"],
                                location=Location(**station["location"]),
                                reason="Nearest reachable charging recovery for low battery",
                            ),
                            *plan.actions,
                        ],
                        "notes": [
                            *plan.notes,
                            "Battery recovery routes to the nearest reachable available station and charges to the configured operating target.",
                        ],
                    }
                )
        try:
            validate_json(plan.model_dump(mode="json"), plan.model_json_schema())
        except JSONSchemaValidationError as exc:
            raise PlanningError(f"Generated plan failed JSON Schema validation: {exc.message}", 500) from exc
        plan_version = self.state.persist_plan(
            db,
            mission_id,
            plan.model_dump(mode="json"),
            [document.model_dump(mode="json") for document in retrieved],
            snapshot["warehouse"]["state_version"],
        )
        self.state.transition_execution_state(db, mission_id, "READY", force=True)
        return PlanningResponse(
            status="READY",
            mission_id=mission_id,
            plan_version_id=plan_version.id,
            retrieval_status=policy_retrieval_status,
            extracted_intent=intent,
            clarification_questions=[],
            contradictions=[],
            retrieved_rules=retrieved,
            plan=plan,
        )
