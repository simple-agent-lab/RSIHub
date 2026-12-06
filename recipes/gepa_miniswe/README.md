# GEPA for MiniSWE

This recipe runs the GEPA reflective-mutation and system-aware merge loop on
the pinned `mini-swe-agent` candidate
(`388da74aad620a384ab47669b17c52133e30e7c3`) over the full 89-task
Terminal-Bench 2.0 benchmark (`terminal-bench@2.0`) with the deterministic
50 Train / 19 Gate / 20 Sealed split (`seed: 0`, verified by `membership_sha256`).

The mutable surface is scoped to the four prompt templates inside
`target/src/minisweagent/config/mini.yaml` using YAML-field component paths:

- `system_template`: `target/src/minisweagent/config/mini.yaml#agent.system_template`
- `instance_template`: `target/src/minisweagent/config/mini.yaml#agent.instance_template` (preserves `{{task}}`)
- `observation_template`: `target/src/minisweagent/config/mini.yaml#model.observation_template`
- `format_error_template`: `target/src/minisweagent/config/mini.yaml#model.format_error_template` (preserves `{{error}}`)

Each generation uses Pareto selection with optional system-aware merge
(`use_merge: true`, `max_merge_invocations: 5`), epoch-shuffled Train
minibatches (`budget_tasks: 5`, `skip_perfect_score: true`), round-robin
component-scoped reflective mutation (`enforce_component_scope: true`), and
paired strict minibatch admission (`validate: minibatch_improvement`,
`criterion: strict`, `incomplete_policy: paired_valid`) before canonical Gate
evaluation.

Prepare and run it on the shared pinned Terminal-Bench 2.0 dataset:

```bash
./scripts/setup_terminal_bench.sh gepa_miniswe
./scripts/run_recipe_demo.sh gepa_miniswe
```
