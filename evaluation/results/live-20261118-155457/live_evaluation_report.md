# Live project evaluation bundle

Generated: 2026-11-18T10:25:16.054070+00:00

Execution mode: live_project_test_mode
Source database: `D:\AISHWARYA_PJ -1MS23CS017\sem07\gen ai\genai_proj_final\gen-ai-robot-project-20261103-231219\genai_robot_project_final_v11\warehouse.db`
Warehouse: `w1` (1643b6ff-ddd8-41f9-99aa-57660d57064b)

## Snapshot state

- State version: 150
- Dimensions: 12 × 8
- Robots: 3
- Packages: 16 (15 READY)
- Blocked cells: 17; restricted cells: 0

## Tracks

- `live-project/`: end-to-end planning, validation, reservation simulation, and delivery.
- `live-command/`: grounding of generated live package instructions against authoritative package state.
- `live-rag/`: RAG top-k/threshold ablation using live warehouse policies and labelled policy queries.
- `live-simulator/`: simulator metrics from the actual live package missions.

Each track contains raw JSON/CSV records and a generated figure. The fixed 130-command benchmark and generated multi-scenario simulator matrix remain separate experiments.

## Limitations

- Live command grounding uses authoritative package labels from the project state and is not a 130-case natural-language benchmark.
- Live RAG uses live warehouse policies with the independently authored policy-query labels; it is not a set of UI-generated query labels.
- Live simulator metrics are the actual time-reservation missions from the live project packages; generated multi-scenario ablations remain under the fixed simulator study.
