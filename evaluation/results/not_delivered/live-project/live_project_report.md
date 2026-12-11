# Live project-data evaluation

Generated: 2026-11-04T06:01:07.586840+00:00

Execution mode: live_project_test_mode

This report was run against a SQLite snapshot of the user's project database. It did not use the fixed 130-command benchmark or procedural generator fixtures.

Source database: `C:\Users\LENOVO\Desktop\gen-ai-robot-project-20261103-231219\genai_robot_project_final_v11\warehouse.db`
Warehouse: `w1` (1643b6ff-ddd8-41f9-99aa-57660d57064b)

## Source state

- Warehouse dimensions: 12 × 8
- Robots: 3
- Packages: 16 (13 READY)
- Charging stations: 3
- Blocked cells: 19; restricted cells: 1
- Source state version: 61

## Measured pipeline outcomes

- Package attempts: 13
- Plan READY rate: 0.31
- Constraint VALID rate: 0.23
- Delivery success: 3/13 (0.23)
- API requests sent: 0; API failures: 0
- Mean planning latency (ms): 120.23
- Total waits: 0; reservation-conflict ticks: 0
- Total collisions recorded: 0

All per-package instructions, extracted intents, plan/validation statuses, raw model traces (when real mode is used), simulator events, and errors are in `live_project_raw.jsonl` and `live_project_raw.csv`.