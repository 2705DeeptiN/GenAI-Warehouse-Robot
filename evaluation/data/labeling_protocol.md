# Mission command benchmark labeling protocol

`mission_commands.jsonl` contains 120 fixed command cases. Each case includes its
scenario fixture, expected extracted fields, expected intent class, and expected
downstream decision.

Labels were authored from the command wording and explicit fixture state, without
calling or consulting the planner being evaluated. The fixtures deliberately
separate language extraction from deterministic warehouse checks: blocked,
out-of-bounds, unreachable, and battery-limited commands can have a complete
extracted intent while still being rejected downstream.

These labels have not received an external human annotation audit. The JSONL is
reproducible and independently authored from model outputs, but a publication
claim requiring independently reviewed ground truth must wait for a second
reviewer to verify every label and record adjudication.
