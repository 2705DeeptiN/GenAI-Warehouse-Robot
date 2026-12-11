# Autonomous Warehouse Backend

This project is a software-only autonomous warehouse mission-planning system. It uses Python 3.11, FastAPI, Pydantic, SQLite, SQLAlchemy, GPT-4o, `sentence-transformers/all-MiniLM-L6-v2`, FAISS, A* search, and a deterministic 2-D simulator. A React/Vite HTML5 Canvas operator surface is included under `frontend/`.

## Install and run

From this folder, install the runtime and development dependencies directly into your existing Python 3.11 installation. A virtual environment is optional; these commands do not require one:

```powershell
py -3.11 -m pip install --upgrade pip
py -3.11 -m pip install -r requirements-dev.txt
```

The dependency install downloads FastAPI, Pydantic, SQLite support, the OpenAI client, JSON Schema validation, NumPy, FAISS, sentence-transformers, and the test tools. The first real-mode embedding call downloads `sentence-transformers/all-MiniLM-L6-v2`; it can be downloaded ahead of time with:

```powershell
py -3.11 -c "from sentence_transformers import SentenceTransformer; SentenceTransformer('sentence-transformers/all-MiniLM-L6-v2')"
```

The API creates the SQLite tables automatically. To start with an empty database, skip the seed command. The optional development fixture below adds one named warehouse with two sample packages:

```powershell
py -3.11 -m app.seed
```

Start the API:

```powershell
py -3.11 -m uvicorn app.main:app --reload
```

Open the generated documentation at `http://127.0.0.1:8000/docs`.

Start the integrated operator console in a second terminal:

```powershell
cd frontend
npm install
npm run dev
```

Open the Vite URL. The single operator screen first asks for every warehouse-generation value; it has no fixed robot count, package count, seed, destination, or demo layout. You can set package count to `0`, then use **Add a new package** to create packages later. After creation, the same screen handles package selection, planning, automatic movement, live map changes, recovery, charging, RAG rules, and validation. The UI renders SQLite-backed state and sends commands back to FastAPI; it is not a second source of truth. The operator journey is documented in `frontend/README.md`.

The default `PLANNER_MODE=test` is an explicit offline parser mode for deterministic tests. It does not call GPT-4o. For real natural-language extraction, set `PLANNER_MODE=real`, provide `OPENAI_API_KEY`, and keep `OPENAI_MODEL=gpt-4o`:

```powershell
$env:PLANNER_MODE = "real"
$env:OPENAI_API_KEY = "your-key"
uvicorn app.main:app --reload
```

Never commit the API key. `.env.example` lists the supported settings.

Run the tests with:

```powershell
pytest
```

## Architecture

`app/models.py` contains the SQLite persistence model for warehouses, grid cells, robots, packages, missions, assignments, charging stations, dynamic environment events, simulator execution events, delivery tracking, plan versions, live-state documents, and versioned `WarehousePolicy` records.

`app/state.py` is the central authoritative state manager. Every operational mutation goes through it and increments `Warehouse.state_version`. The version is persisted with events so clients can detect stale state. Dynamic obstacle, robot, and charging-station events update the underlying SQLite state before the event is recorded.

`app/rag.py` keeps stable warehouse policies separate from live operational state. The default policy set covers safety, battery reserves, urgent priority, robot capabilities, approved charging, and operational restrictions. Policy content, category, version, metadata, and unique ID are persisted in SQLite. Active policy content and the current live-state document are embedded, normalized, and indexed in a per-warehouse FAISS `IndexFlatIP` index. Policy changes invalidate the in-memory index and the next retrieval rebuilds it; the explicit rebuild endpoint can force synchronization.

`app/main.py` exposes documented FastAPI endpoints for state, entity lists/details, mission creation/status/tracking, assignments, event history, simulation status, dynamic events, planning, and recovery. Local Vite origins are permitted by CORS for the operator console. The API never returns a fake live array.

`app/generator.py` creates reproducible variable-size worlds from a seed. It reserves robot starts, stations, package locations, and storage locations before adding shelves, and checks connectivity between reserved operational locations while generating the map. No fixed obstacle layout is required.

`app/pathfinding.py` implements four-direction A* with a heap priority queue and Manhattan heuristic. It treats blocked, restricted, and occupied cells as non-walkable, reports `NO_PATH`, and ranks recovery alternatives by path length, estimated energy, turn count, obstacle clearance, and risk score.

`app/constraints.py` keeps action validity, path feasibility, battery, priority, safety, and collision checks separate. It returns a structured `VALID` or `INVALID` result with the affected action, location, reason, paths, and metrics. Battery uses each robot's persisted `energy_per_cell`; urgent missions cannot wait before pickup; unavailable robots and charging stations are unsafe.

`app/simulation.py` executes only one validated cell per `/simulation/step`; `/simulation/tick` applies that same rule to every ready mission in one warehouse tick. It reads each robot's actual persisted position, resolves occupancy as missions advance, pauses blocked or unsafe segments, records simulator execution events, and only then updates position, battery, path, and execution state. When remaining energy cannot complete the next mission segment, it searches for the nearest available charging station reachable with current battery, inserts a validated `CHARGE` action, and resumes only after charging. There is no teleportation and the planner still does not execute GPT actions directly.

`app/recovery.py` implements Objective 4's hierarchical recovery. It first checks the persisted remaining route against the new authoritative state and tries a local A* alternative from the actual robot position. A local repair persists a validated replacement plan with `created_by=recovery-local` and never invokes the LLM. If no local route or constraint-safe continuation exists, it builds a structured report containing the mission, robot, package status, retrieved rules, environment version, existing plan, original route, and exact violations. Test mode revises deterministically; real mode sends that report to GPT-4o with strict Plan JSON Schema output. Every candidate is Pydantic-validated, route-checked by A*, and run through the complete constraint engine before persistence or execution.

`MissionRecoveryEvent` records the trigger, old/new environment versions, original/new routes, violation type, strategy, LLM invocation, revision count, recovery time, additional path cost, final outcome, and diagnostic details. Diagnostic details include ranked failure explanations, candidate recovery options, selected route cost, and diagnosis quality without fabricating rows. Mission execution state is persisted separately from delivery status and follows `CREATED -> PLANNING -> VALIDATING -> READY -> EXECUTING -> PAUSED -> REPLANNING -> REVALIDATING -> RESUMED -> COMPLETED/FAILED`.

`app/state.py` handles interactive and procedural dynamic events: temporary obstacle add/remove, aisle block/open, restricted regions, charging station changes, robot status, battery updates, and urgent task creation. Each relevant mutation increments the warehouse state version and records timestamp, event type, affected cells/entities, previous state, new state, and resulting version. A persisted plan carries the state version used for validation; the simulator revalidates each movement segment against the current version.

Delivery is deliberately strict. A mission must be assigned, receive simulator-confirmed `PICKUP_SUCCESS`, receive simulator-confirmed movement, receive `ARRIVED_DESTINATION` at the exact destination, and then receive `DROPOFF_SUCCESS` at that same location. Only the final dropoff event changes the mission and package to `DELIVERED`.

## Exact instruction to plan and RAG flow

1. `POST /planning/mission` receives a natural-language instruction and a warehouse ID.
2. The state manager reads current persisted robot positions, battery, capabilities, assignments, package status, grid obstacles, charging-station status, active missions, and the monotonic state version. Temporary obstacles remain authoritative grid state in SQLite; the vector index is never their sole source.
3. The live snapshot is synchronized as a separate live-state document. Stable active policies are loaded separately from `WarehousePolicy`. In real mode both are embedded by `sentence-transformers/all-MiniLM-L6-v2` with normalized vectors and searched by FAISS `IndexFlatIP`; test mode uses deterministic offline embeddings with the same retrieval contract.
4. The instruction is embedded and top-k policy/state candidates are scored by inner product. Candidates include source policy IDs, categories, versions, metadata, text, and scores. Results below `RAG_MIN_SCORE` become `NO_RELEVANT_RESULTS`; an empty index becomes `NO_KNOWLEDGE`.
5. Only relevant policy results are injected into the GPT-4o prompt alongside the complete live authoritative snapshot. The prompt carries retrieval status and explicitly forbids inventing warehouse facts when no relevant policy was retrieved. The GPT-4o call uses strict JSON Schema structured output, with timeout and provider-error handling.
6. The result is checked against authoritative IDs. Missing package or robot references become clarification or contradiction responses; the planner never invents them. Blocked or out-of-bounds destinations are contradictions.
7. A valid request creates or uses a persisted mission, then builds a constrained advisory plan containing only `PICKUP`, `MOVE`, and `DROPOFF` in this objective. `CHARGE` and `WAIT` are legal schema actions for future planning extensions.
8. The plan is validated with both Pydantic and JSON Schema, persisted as a `PlanVersion` with the policy context and state version, and returned to the caller. `GET /missions/{mission_id}/context` exposes the stored policy context plus a fresh live-state snapshot. The plan is marked `NOT_EXECUTED` and `UNVERIFIED`; no A* route is calculated and no action is executed.

## Objective 3 execution flow

1. A generated or manually created warehouse persists every grid cell, robot, package, station, and operational status in SQLite.
2. `POST /path/calculate` snapshots that authoritative state and runs A* from the requested start, or the robot's actual current position, to the destination.
3. `POST /constraints/validate` loads either a persisted plan version or an inline plan and runs each validator. A plan built against an older state version is invalid until it is revalidated.
4. `POST /simulation/step` identifies the next target action, validates the current segment and battery budget, and moves at most one cell. A blocked route causes a pause and route recovery attempt; a valid recovery route resumes from the robot's actual coordinates.
5. Every movement and environment change creates a versioned event. Collision checks use the current positions of all other robots, so two robots cannot occupy the same cell.

Assumptions are explicit and configurable: one four-direction move consumes `energy_per_cell` battery percentage, A* cost is one per move, cell occupancy is a hard collision constraint, priority `8-10` is urgent, restricted cells are never traversable, charging requires an available station, and each warehouse stores its own maximum charge target (default `100%`). A robot is sent to a charging recovery when its battery is at or below `10%`, or when the remaining route genuinely needs more energy than it has. After the simulator confirms charging, it removes that completed charge stop and continues the delivery; it does not return to the charger at `99%`. For urgent work, the planner selects the available robot with the highest battery, while safety and feasibility still win. The generator preserves connectivity between reserved operational locations but does not promise a route through later dynamic blockages.

## Objective 4 recovery flow

1. A dynamic event mutates SQLite state and increments the warehouse version. If a changed cell intersects a robot's persisted future path, that robot and mission are marked `PAUSED`.
2. Before a simulator step, the stored future path is checked from the robot's actual position. A changed path triggers Level 1 local recovery. A* searches the current grid while respecting obstacles, restricted cells, and other robot occupancy.
3. The candidate local route is given a remaining-phase plan. Battery, priority, safety, collision, action, and state-version constraints are all re-run. A valid candidate is persisted and the robot resumes without GPT-4o.
4. If local recovery fails, Level 2 builds a complete revision report and enters `REPLANNING`. Real mode invokes GPT-4o; test mode uses a deterministic revision policy, including charging before delivery when an available station can make the energy budget feasible.
5. Each revision gets a fingerprint. Repeated plans stop the loop, and the configured attempt bound is enforced. A candidate that fails any mandatory constraint is never persisted as executable and never moved by the simulator.
6. A successful revision transitions through `REVALIDATING` to `RESUMED`. A genuine infeasibility ends in `FAILED` with a recovery record instead of an invented route. Alternate robot assignment is supported before pickup when a revised plan names another authoritative, available robot.

The novel behavior is the event-triggered hierarchy and its audit boundary: standard A* only finds a route, and standard LLM replanning often regenerates an entire plan for every disturbance. Here, route invalidation is detected against the robot's persisted future path, local repair is attempted first, candidate routes are scored for energy and risk, mission-level revision is conditional on local failure, and every LLM candidate must pass the same live-state A* and constraint gate before it can be executed.

Illustrative traces:

```text
state 4 -> OBSTACLE_ADDED on persisted future route -> state 5 / PAUSED
        -> local A* alternative -> full validation VALID
        -> PlanVersion 2 (recovery-local) -> RESUMED -> one-cell execution

state 4 -> BATTERY_CHANGED to 1% -> state 5 / local validation BATTERY INVALID
        -> REPLANNING -> test revision or GPT-4o revision adds CHARGE
        -> A* + complete validation VALID -> PlanVersion 2 -> RESUMED

blocked destination with no charging station or alternate robot:
        -> bounded revisions repeat or exhaust -> FAILED / INFEASIBLE
        -> no revised plan is executed
```

## Integrated operator walkthrough

Start the API and console in two terminals:

```powershell
# terminal 1, repository root
py -3.11 -m app.seed
uvicorn app.main:app --reload

# terminal 2, repository root
cd frontend
npm install
npm run dev
```

Open the Vite URL, which may be `http://localhost:5173` or the next available local port such as `5174`. Enter the warehouse name, dimensions, seed, shelf ratio, robot count, package count, and charging-station count, then click **Create warehouse**. The generator creates operational locations and saves them to SQLite; no package destination is supplied by the frontend.

Open **Mission**. Choose a package, choose a robot for normal work, or select urgent priority so the planner automatically chooses the available robot with the highest battery. Then click **Create safe plan**. The live mission pipeline shows the actual planning, RAG context, validation, recovery, and simulator states. Safety is checked automatically; start **all automatic movement** when the result is `VALID`. The frontend calls `/simulation/tick`, while the backend validates every cell for every ready robot.

The live map uses short labels such as `R1`, `P1`, and `C1`; the Fleet & packages tab shows full database names and references. `S` is a shelf or obstacle and purple is the current route. Click a map cell under **Warehouse map** to block or clear it. The map, route, state version, and Activity tab update from the backend.

If a changed cell affects the route, automatic movement pauses safely. Click **Recover route** to try local A* recovery first and mission-level revision only when needed. The live mission pipeline updates with the recovery and revalidation result.


## Key endpoints

```http
POST /warehouses
GET /warehouses/{warehouse_id}/state
DELETE /warehouses/{warehouse_id}
GET /warehouses/{warehouse_id}/robots
GET /robots/{robot_id}
GET /warehouses/{warehouse_id}/packages
GET /packages/{package_id}
POST /warehouses/{warehouse_id}/missions
POST /missions/{mission_id}/assign
GET /missions/{mission_id}/status
GET /missions/{mission_id}/tracking
GET /missions/{mission_id}/plan-versions
GET /missions/{mission_id}/context
POST /missions/{mission_id}/execution-events
POST /warehouses/{warehouse_id}/dynamic-events
POST /warehouses/{warehouse_id}/reset
POST /warehouses/{warehouse_id}/policies
GET /warehouses/{warehouse_id}/policies
GET /warehouses/{warehouse_id}/policies/{policy_id}
PUT /warehouses/{warehouse_id}/policies/{policy_id}
POST /warehouses/{warehouse_id}/retrieval
POST /warehouses/{warehouse_id}/retrieval/rebuild
POST /warehouses/generate
POST /path/calculate
POST /constraints/validate
POST /simulation/step
POST /simulation/tick
POST /simulation/random-event
POST /missions/{mission_id}/recover
GET /missions/{mission_id}/recovery-events
GET /warehouses/{warehouse_id}/events
GET /warehouses/{warehouse_id}/simulation/status
POST /planning/mission
```

Simulator event example:

```json
{
  "robot_id": "existing-robot-id",
  "event_type": "DROPOFF_SUCCESS",
  "location": {"x": 10, "y": 6},
  "source": "simulator",
  "simulator_confirmed": true
}
```

The ID must belong to the assigned robot, and this event is rejected unless the mission already has simulator-confirmed arrival at `(10, 6)`.

## Files

- `app/models.py`: SQLite entities.
- `app/schemas.py`: request, response, mission, action, and JSON Schema models.
- `app/state.py`: authoritative state manager and safe delivery transitions.
- `app/rag.py`: versioned SQLite policies, live-state separation, embeddings, FAISS retrieval, and index synchronization.
- `app/planning.py`: test-mode extraction, GPT-4o extraction, contradiction handling, and plan persistence.
- `app/generator.py`: seeded variable-dimension warehouse generation with connectivity checks.
- `app/pathfinding.py`: A* route search, path validation, and alternative route calculation.
- `app/constraints.py`: independent plan constraint validators and structured violations.
- `app/simulation.py`: one-cell safe execution, route recovery, battery accounting, and procedural events.
- `app/recovery.py`: local route repair, bounded mission revision, recovery state machine, and research logging.
- `app/main.py`: FastAPI application and documented endpoints.
- `app/seed.py`: explicit development-data command.
- `frontend/`: React/Vite operator UI and HTML5 Canvas warehouse view.
- `tests/test_api.py`: Objective 1/2 state-version, delivery-gate, policy relevance, empty retrieval, index rebuild, and planner-context coverage.
- `tests/test_objective3.py`: A* reachability and recovery, battery/priority/collision validation, seeded generation, and one-cell simulation coverage.
- `tests/test_objective4.py`: local-vs-LLM recovery distinction, dynamic route repair, charging revision, validation gating, and recovery audit records.
- `tests/test_end_to_end.py`: structured planning, fresh state-version validation, one-cell simulation, dynamic obstacle recovery, and genuine infeasibility journey.

## Reproducible research evaluation

The `app.evaluation` package runs fixed command and policy-query benchmarks plus generated simulator scenarios. It writes per-case JSONL and CSV records, summary JSON, a Markdown report, and PNG/SVG graphs. Aggregate values are calculated from the saved records. Execution mode is stored on every result. See [RESEARCH_GAP_REPORT.md](RESEARCH_GAP_REPORT.md) for the requirement-by-requirement implementation status and the actual results and limits of the included run.

Run a small deterministic evaluation from the repository root:

```powershell
python -m app.evaluation.cli all --mode test --quick --output evaluation/results/run-01
```

Run a configured scenario sweep:

```powershell
python -m app.evaluation.cli simulator --config evaluation/configs/reproducible_matrix.json --output evaluation/results/full-run
```

Run the production planner and simulator against a snapshot of an existing project SQLite database. This reads the selected warehouse, robots, packages, obstacles, charging stations, policies, and state version from the project database; it does not use `mission_commands.jsonl` or the procedural scenario generator. The source database is copied first, so UI data is not mutated. Replace `warehouse-fresh.db` with the database used by the running project, and pass `--warehouse-id` when the file contains multiple warehouses:

```powershell
python -m app.evaluation.cli live-project --mode test --database warehouse-fresh.db --output evaluation/results/live-project-run
```

The live-project output contains `live_project_results.json`, per-package JSONL/CSV records, a Markdown report, and `live_project_metrics.png`. The command measures plan readiness, production constraint validation, retrieval status, simulator-confirmed delivery, waits, reservation conflicts, collisions, energy, and real planning latency on the copied project state. In `--mode real`, the same command sends the actual instruction and live snapshot to GPT-4o only when `OPENAI_API_KEY` is available; otherwise it records the failure and does not substitute deterministic output.

To run all evaluation tracks against one immutable snapshot of the current UI database, use `live-all`. It creates `live-project/`, `live-command/`, `live-rag/`, and `live-simulator/` subfolders plus `live_evaluation_manifest.json` and `live_evaluation_report.md`:

```powershell
python -m app.evaluation.cli live-all --mode test --database warehouse-ui-demo.db --output evaluation/results/live-all-run
```

The live RAG track runs the existing no-RAG/top-k/threshold ablation against the policy documents in the project snapshot. Its query labels remain the independently authored `evaluation/data/policy_queries.json`; it must not be described as UI-generated query accuracy. The live command track is a grounded smoke evaluation over READY packages from the project state, while the live simulator track reports the actual time-reservation missions executed from that same snapshot. The fixed 130-command benchmark and generated multi-scenario simulator study remain separate experiments under `all`.

To keep evaluating automatically whenever the UI database changes, run the watcher. It performs one initial bundle and then writes a timestamped subfolder for each detected database/state-version change. Stop it with Ctrl+C:

```powershell
python -m app.evaluation.cli live-all --mode test --database warehouse-ui-demo.db --watch --output evaluation/results/live-watch
```

Run the labelled natural-language benchmark through GPT-4o only after setting a valid key:

```powershell
$env:OPENAI_API_KEY = "your-key"
python -m app.evaluation.cli benchmark-missions --mode real --output evaluation/results/gpt4o-run
```

Real mode never falls back to the deterministic parser. If the key is absent, the command writes `gpt4o_not_run.json`; provider errors and invalid outputs remain in the raw records. The current command benchmark contains 130 labelled cases. Its labels were authored separately from model outputs, but still need an external human audit before being described as independently reviewed ground truth; see `evaluation/data/labeling_protocol.md`.

`--mode test` runs the existing deterministic parser and the explicit offline retrieval backend. Those rows are labelled `deterministic_test` or `deterministic_test_mode`; they are not GPT-4o or MiniLM/FAISS results. Real RAG evaluation requires the configured MiniLM model, FAISS, and NumPy. The experiment records any missing real-mode dependency instead of silently substituting the offline backend.

The simulator tick now supports `time_reservation` (the default) and `sequential` (the existing baseline). Time-indexed cell and edge reservations prevent vertex conflicts and edge swaps. A blocked multi-robot cycle can trigger a one-cell safe yield; if there is no safe cell or enough battery, the simulator reports a wait and retries on a later tick. This is a synchronous software simulator scheduler, not hardware-level simultaneous actuation. The evaluation matrix compares both tick modes on the same generated seeds and scenario settings.

Allocation strategies are configurable as `highest_battery`, `nearest_available`, `minimum_completion_time`, and `energy_aware`. Estimates use current A* routes, battery, movement speed, charging station availability, and package weight when a robot has an explicitly configured `max_payload_weight`. The simulator has no charge-rate or wall-clock duration model, so charge waiting time is not estimated as physical time.

Summary files include sample counts, success and failure counts, mean, standard deviation, descriptive 95% confidence intervals, and paired scheduler differences when the same scenario is present in both modes. The runner reports descriptive intervals only; it does not claim statistical significance. LLM planning ablations that require GPT-4o have not run when credentials are unavailable.
