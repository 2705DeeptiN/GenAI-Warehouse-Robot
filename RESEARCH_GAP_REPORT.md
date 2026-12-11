# Research gap and evidence report

Run date: 2026-11-03. The included experiment bundle was run on Windows 11 with Python 3.13.3 in deterministic test mode. It contains measured software outputs, not GPT-4o or MiniLM/FAISS results. The single-seed simulator smoke run is too small to support general performance or safety claims.

The evaluator now has separate `live-project` and `live-all` modes. Both snapshot a selected project SQLite database and run the production planner, retrieval, constraint engine, allocation, and time-reservation simulator against the actual warehouse records. `live-all` additionally writes separate live command-grounding, live-policy RAG-ablation, and live-simulator reports from the same immutable snapshot. This is distinct from the fixed benchmark mode and does not mutate the UI database. The optional `--watch` mode reruns timestamped live-all bundles when the SQLite file/state version changes.

The included `live-project-auto-2026-11-03` run used the actual `warehouse.db` and automatically selected its `Development Warehouse` because it was the newest warehouse containing READY packages. It attempted the two real project packages and delivered both in the copied database.

## Executed results

| Experiment | Sample | Measured result | Limits |
|---|---:|---|---|
| Mission command benchmark | 130 commands | Deterministic parser intent accuracy 84.62%; package grounding 84.62%, destination 100%, robot ID 92.31%, priority 100%; correct rejection 69.23%; correct clarification 100%; 10 false accepts and 0 false rejects; downstream validation accuracy 84.62%. | No API calls were made. API latency/failure and JSON response validity are unavailable (`api_request_count=0`, JSON schema rate is null). Pydantic intent validity in this deterministic run was 100%. Mission delivery was not run for each natural-language case. Labels have not had an external independent human audit. |
| Policy retrieval | 7 queries × 10 conditions = 70 records | Deterministic test backend; best recorded setting was top-k 3 / threshold 0.12 (precision 0.389, recall 0.833, F1 0.530, MRR 0.639). No-RAG baseline F1 was 0.0. The sole no-relevant query was handled correctly by the baseline (1/1); every active retrieval setting returned a result for it (0/1 correct). | This is not MiniLM/FAISS. `faiss-cpu` and `sentence-transformers` are absent. Seven queries are a small authored set, not an independently reviewed benchmark. |
| Simulator and allocation | 16 trials; 8 paired scheduler comparisons | One seed (1701), 8×8 grid, 5% shelves, 2 robots, 2 packages, 1 station, battery profile [100, 70], dynamic obstacle off/on, four allocation strategies, sequential/time-reservation scheduler. All 16 trial outcomes delivered both missions; 0 recorded collisions; 0 deadlock detections. Paired time-reservation minus sequential means: +3.25 ticks and +2.50 energy units, with 0 collision difference. | One seed and two scenarios per strategy/scheduler; intervals are descriptive and do not establish significance. This run did not exercise deadlock resolution, impossible missions, unavailable charging, alternate grid sizes/densities, or low-battery failures. Scheduler is synchronous software simulation, not hardware concurrency. |
| Live project database run | 2 actual READY packages from `warehouse-fresh.db` | The selected `Development Warehouse` had 12×8 dimensions, 2 robots, 2 READY packages, 1 charging station, 1 blocked cell, state version 6, and 6 stored policies. Both actual package instructions reached `READY`, passed production constraints, and were simulator-delivered: 2/2 deliveries, 0 collisions, 0 waits, mean 17 ticks, mean 14 energy units, mean planning latency 534.47 ms in deterministic test mode. | This measures one copied project state and two package attempts. It is not a general benchmark and still is not GPT-4o/MiniLM/FAISS evidence. |
| Live project database run (`warehouse.db`) | 2 actual READY packages from the original project database | The selected `Development Warehouse` was 12×8 with 2 robots, 2 READY packages, 1 charging station, 1 blocked cell, state version 6, and 6 stored policies. Both packages reached `READY`, passed constraints, and were simulator-delivered: 2/2 deliveries, 0 collisions, 0 waits, mean 17 ticks, mean 14 energy units, mean planning latency 274.81 ms in deterministic test mode. | This remains a two-package snapshot; it is direct project-state evidence, not a population-level claim. |
| Regression suite | 30 tests | Full pytest suite passed after the implementation changes. | This verifies the tested backend behavior; it is not a physical robot or production-scale validation. |

The full configured scenario matrix in `evaluation/configs/reproducible_matrix.json` was not run. It expands to 6,144 strategy/scheduler trials. The included quick matrix intentionally runs only 16.

## Requirement status

| Research requirement | Implemented? | Experiment executed? | Actual result available? | Evidence / status |
|---|---|---|---|---|
| 1. GPT-4o mission understanding benchmark | Evaluation instrumentation and a 130-case dataset are implemented. Live-project mode also sends actual project-state instructions when real mode is selected. | No real call in the included run; no API key was used. | Deterministic benchmark and live-project test-mode metrics are available; no GPT-4o result. | `evaluation/data/mission_commands.jsonl`; `evaluation/data/labeling_protocol.md`; `evaluation/results/research-run-2026-11-03/gpt4o_status.json`; `evaluation/results/live-project-2026-11-03/live_project_results.json`. Labels still need external review. |
| 2. Controlled ablations A–G | Partial. No-RAG, scheduler mode, and four allocation strategies are configurable. Full LLM/schema/state/RAG ablations and local-only vs hierarchical recovery ablations are not implemented as a complete controlled suite. | Partial comparisons only: offline retrieval, scheduler modes, and allocation methods ran. | Results for those limited comparisons only; no A–G ablation result. | `app/evaluation/runner.py`; `app/evaluation/allocation.py`; `rag_results.json`; `simulator_results.json`. |
| 3. Multi-robot collision safety | Time-indexed cell and edge reservations, vertex/edge-swap checks, future-cell reservations, waits, and safe-yield handling are implemented and unit tested. | Yes, 16 software simulator trials plus reservation/deadlock-focused tests. | 0 collisions in this small run; no deadlock was observed in the run. | `app/reservations.py`; `app/simulation.py`; `tests/test_time_reservations.py`; `tests/test_research_evaluation.py`; simulator raw records. The implementation makes no hardware or general collision-free claim. |
| 4. Reproducible scenario generation | Configurable seeded scenario runner covers dimensions, density, robots, packages, batteries, charging availability, dynamic obstacles, and impossible missions. Live-project mode separately consumes existing project state. | Yes, quick 16-trial subset and one live project snapshot. | Results for one seed/grid quick matrix plus two actual project packages. | `evaluation/configs/reproducible_matrix.json`; `app/evaluation/runner.py`; `evaluation/results/live-project-2026-11-03/`. The full 6,144-trial matrix remains unexecuted. |
| 5. Robot allocation and energy | Four allocation strategies use current state, A* route costs, battery, movement speed, reachable chargers, and optional configured payload weight. | Yes, four strategies in the 16-trial quick study. | Measured outcomes are available; in this sample energy-aware/minimum-time/nearest had mean 14 ticks and 17 energy units under sequential scheduling; highest-battery had 15 ticks and 19 units. | `app/evaluation/allocation.py`; `evaluation/results/research-run-2026-11-03/simulator_results.json` and raw CSV/JSONL. The simulator has no charge-rate or wall-clock charging model; these small-sample differences are descriptive. |
| 6. RAG effectiveness | Query benchmark, no-RAG baseline, top-k/threshold sweep, ranking metrics, and raw retrieval outputs are implemented. | Yes, in deterministic test retrieval mode. | Deterministic retrieval metrics are available; real MiniLM/FAISS metrics are not. | `evaluation/data/policy_queries.json`; `rag_results.json`; `rag_raw.jsonl`; `rag_environment.json`. The environment metadata records the missing dependencies. |
| 7. Statistical validation | Mean, sample standard deviation, descriptive 95% intervals, Wilson success intervals, and paired scheduler differences are implemented. | Yes, calculated from the quick run records. | Yes, but based on very small samples; no significance claim. | `app/evaluation/statistics.py`; `simulator_results.json`; `simulator_report.md`. |
| 8. Results and visualization | CSV, JSON, JSONL, Markdown summary, and PNG/SVG figures are generated from recorded trials, including live-project data. No frontend research dashboard or A–G ablation chart is included. | Yes, for the experiments that ran. | Figures and raw outputs are available for deterministic benchmark/retrieval/simulator and live project results. | `evaluation/results/research-run-2026-11-03/` and `evaluation/results/live-project-2026-11-03/` (`live_project_metrics`, raw/result files). |
| 9. Code quality and regression | Removed the hardcoded recovery confidence/quality values; added optional payload constraint and regression tests while preserving API workflows. | Yes. | Full suite: 30 passed. | `tests/`; `app/recovery.py`; `app/constraints.py`; `app/models.py`; `app/schemas.py`. |

## Reproduction

From the project root, run the included deterministic smoke study:

```powershell
python -m app.evaluation.cli all --mode test --quick --output evaluation/results/reproduction
```

To attempt the real command benchmark, provide a valid `OPENAI_API_KEY` and run `benchmark-missions --mode real`. Real mode does not substitute the deterministic parser when credentials or provider access are unavailable. Real MiniLM/FAISS evaluation also requires installing the declared optional dependencies and successfully loading the configured embedding model.

To evaluate the actual project database used by the UI, use:

```powershell
python -m app.evaluation.cli live-project --mode test --database warehouse-fresh.db --output evaluation/results/live-project-run
```

This creates a consistent SQLite snapshot first. It measures the production pipeline on the selected warehouse's actual records and keeps the UI database unchanged. Use `--warehouse-id` when the file contains multiple warehouses.

For separate live tracks from the same snapshot, use:

```powershell
python -m app.evaluation.cli live-all --mode test --database warehouse-ui-demo.db --output evaluation/results/live-all-run
```

The bundle contains end-to-end project results, grounded live command results, a live-policy RAG top-k/threshold ablation, and simulator metrics. `--watch` can be added to rerun a timestamped bundle after each detected UI database/state-version change. The live command and RAG tracks retain their stated label limitations; they do not turn one or two READY packages into a general 130-command benchmark.
