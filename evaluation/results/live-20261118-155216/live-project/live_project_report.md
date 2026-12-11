# Live project-data evaluation

Generated: 2026-11-18T10:22:30.088427+00:00

Execution mode: live_project_test_mode

This report was run against a SQLite snapshot of the user's project database. It did not use the fixed 130-command benchmark or procedural generator fixtures.

Source database: `D:\AISHWARYA_PJ -1MS23CS017\sem07\gen ai\genai_proj_final\gen-ai-robot-project-20261103-231219\genai_robot_project_final_v11\warehouse.db`
Warehouse: `w1` (1643b6ff-ddd8-41f9-99aa-57660d57064b)

## Source state

- Warehouse dimensions: 12 × 8
- Robots: 3
- Packages: 16 (11 READY)
- Charging stations: 3
- Blocked cells: 20; restricted cells: 1
- Source state version: 119

## Measured pipeline outcomes

- Package attempts: 11
- Plan READY rate: 0.91
- Constraint VALID rate: 0.91
- Delivery success: 10/11 (0.91)
- API requests sent: 0; API failures: 0
- Mean planning latency (ms): 97.68
- Total waits: 0; reservation-conflict ticks: 0
- Total collisions recorded: 0

All per-package instructions, extracted intents, plan/validation statuses, raw model traces (when real mode is used), simulator events, and errors are in `live_project_raw.jsonl` and `live_project_raw.csv`.