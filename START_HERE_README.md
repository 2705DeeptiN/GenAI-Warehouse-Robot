# Start here: run the warehouse project from zero

This guide assumes Windows PowerShell and the supplied project folder.

The project folder is:

```text
D:\Downloadss\this is the end\this is the end\selected_project\genai_robot_project_final_v11
```

The commands below use the existing global Python installation in test mode. Test mode is deterministic and does not call GPT-4o.

## 1. Open the project

Extract the ZIP and open the folder containing these items:

```text
app
frontend
evaluation
tests
README.md
pyproject.toml
```

Click the folder address bar, type `powershell`, and press Enter.

If the PowerShell prompt starts with `(.venv)`, leave the virtual environment first:

```powershell
deactivate
```

Do not run `python -m pip install -e ".[dev]"` with Python 3.13. The project metadata requires Python 3.11. The supplied environment already has the packages needed for the deterministic run.

## 2. Start the backend

Open the first PowerShell window in the project folder and run this single line:

```powershell
$env:PLANNER_MODE="test"; $env:DATABASE_URL="sqlite:///./warehouse-ui-demo.db"; python -m app.seed; python -m uvicorn app.main:app --reload
```

Keep this window open. A successful start shows:

```text
Uvicorn running on http://127.0.0.1:8000
```

The API documentation is at:

```text
http://127.0.0.1:8000/docs
```

## 3. Start the web interface

Open a second PowerShell window and run:

```powershell
Set-Location "D:\Downloadss\this is the end\this is the end\selected_project\genai_robot_project_final_v11\frontend"; npm install; npm run dev
```

Open the `Local` URL printed by Vite, usually:

```text
http://localhost:5173
```

## 4. Use the application

Create a warehouse with these simple values:

```text
Width: 12
Height: 8
Seed: 1701
Shelf ratio: 0.05
Robots: 2
Packages: 2
Charging stations: 1
```

Then:

1. Select a package.
2. Click **Create safe plan**.
3. Review the route, robot assignment, battery, policy/RAG context, and validation result.
4. Click **Start all automatic movement**.
5. Click a map cell to add or remove an obstacle.
6. Click **Recover route** to see route recovery.
7. Review Fleet, Packages, and Activity for robot movement, charging, recovery, and state changes.

The reservation scheduler, allocation comparisons, and detailed experiment statistics are recorded by the backend/evaluation runner rather than shown as dedicated UI panels.

## 5. Run all research evaluations

Open a third PowerShell window. Run this one-line command from the project folder:

```powershell
python -m app.evaluation.cli all --mode test --quick --output evaluation/results/first-run
```

Wait for these messages:

```text
Mission command cases: 130 (deterministic_test)
RAG queries/configurations recorded: 70
Simulator trials: 16
```

This creates mission-command, retrieval, and simulator results in one folder.

## 6. Run against the actual project database

The fixed quick evaluation above is a reproducibility benchmark. To use the warehouse, robots, packages, obstacles, charging stations, policies, and state version from a real project SQLite database, run:

```powershell
python -m app.evaluation.cli live-project --mode test --database warehouse-fresh.db --output evaluation/results/live-project-run
```

The evaluator takes a SQLite backup first and runs the production planner, retrieval, constraints, and time-reservation simulator only on the backup. It does not modify the UI database. If the file contains multiple warehouses, select one explicitly:

```powershell
python -m app.evaluation.cli live-project --mode test --database warehouse.db --warehouse-id YOUR_WAREHOUSE_ID --output evaluation/results/live-project-run
```

Open the live-project records:

```powershell
explorer "D:\Downloadss\this is the end\this is the end\selected_project\genai_robot_project_final_v11\evaluation\results\live-project-run"
```

Look at `live_project_report.md`, `live_project_results.json`, `live_project_raw.csv`, and `live_project_metrics.png`. These values come from the copied project database, not the fixed command dataset.

To run the separate command-grounding, RAG ablation, simulator, and end-to-end reports against one current UI-database snapshot, use:

```powershell
python -m app.evaluation.cli live-all --mode test --database warehouse-ui-demo.db --output evaluation/results/live-all-run
```

This creates `live-project`, `live-command`, `live-rag`, and `live-simulator` folders plus a bundle manifest and report. The live RAG folder uses the live warehouse policy documents with the labelled policy-query set; it is not a claim of UI-generated query accuracy. The live command folder uses authoritative package state labels, and the live simulator folder contains the actual missions executed from the same snapshot.

To rerun automatically whenever the UI writes a new database/state version, use:

```powershell
python -m app.evaluation.cli live-all --mode test --database warehouse-ui-demo.db --watch --output evaluation/results/live-watch
```

Press **Ctrl+C** to stop the watcher. Each detected state change gets its own timestamped result folder; the source UI database is only read and backed up, never modified by evaluation.

## 7. Open every result

```powershell
explorer "D:\Downloadss\this is the end\this is the end\selected_project\genai_robot_project_final_v11\evaluation\results\first-run"
```

Important files:

```text
mission_command_results.json       Mission benchmark summary
mission_command_raw.csv            Every mission benchmark record
mission_command_accuracy.png       Mission benchmark graph

rag_results.json                   Retrieval summary
rag_raw.csv                        Every retrieval record
rag_f1.png                         Retrieval graph

simulator_results.json             Simulator/allocation summary
simulator_report.md                Readable simulator report
simulator_raw.csv                  Every simulator trial
simulator_comparison.png           Simulator graph
```

CSV files open in Excel. JSON and JSONL files contain the detailed records. PNG files are the generated graphs.

## 8. Run the tests

From the project folder:

```powershell
$env:TEMP = (Get-Location).Path; $env:TMP = $env:TEMP; python -m pytest -q
```

A successful run ends with a result similar to:

```text
30 passed
```

## 9. Run a larger simulator study

The configured matrix is much larger and can take a long time. Run it only when needed:

```powershell
python -m app.evaluation.cli simulator --config evaluation/configs/reproducible_matrix.json --output evaluation/results/full-run
```

It writes results only after the complete matrix finishes. Do not start it twice.

## 10. Run real GPT-4o mode

Only run this when a valid API key is available:

```powershell
$env:OPENAI_API_KEY="your-real-api-key"; $env:PLANNER_MODE="real"; python -m app.evaluation.cli benchmark-missions --mode real --output evaluation/results/gpt4o-run
```

A real run must show `execution_modes` containing `real` and a nonzero `api_request_count`. An `api_key_present: true` field alone does not prove that GPT-4o ran.

## 11. Truthful interpretation

The included quick evaluation is deterministic test mode. It is not a GPT-4o result and it is not a real MiniLM/FAISS result. The exact implementation status, measured results, and remaining limitations are documented in:

```text
RESEARCH_GAP_REPORT.md
```
