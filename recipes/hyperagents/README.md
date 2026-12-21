# HyperAgents

HyperAgents-style search evolves more than the target agent. The mutable
surface includes the agent and all operators, so improvements
can come from behavior, process, or memory. The population stays small but
branchy, and parent choice is randomized to explore different process variants
instead of always following the current best score.

The MiniSWE target is pinned to commit
`388da74aad620a384ab47669b17c52133e30e7c3`, whose checked-in `uv.lock` is part
of the candidate runtime contract. Because upstream does not track that lock,
workspace initialization generates and freezes it explicitly.

`children_per_gen: 1` creates one candidate per round.
`surface.include` exposes `target/**` plus `operators/**`.
`select.operator: score_child_prop` balances score with valid-child count (`child_count_mode: valid_parents`), and the driver checks out `operators/select.py` from `select_source: latest_valid` with automatic fallback to `best` / `gen/0`.
`rollout.operator: harbor` evaluates the selected parent on all 50 deterministic Train tasks (`budget_tasks: 50`, `task_sampling: head`) without exposing Gate or Sealed data (`expose_gate_data: false`).
`analyze.operator: trace_browser` exposes current traces, metrics, and history through the normalized feedback bundle, including sanitized `feedback/archive-summary.json` and cross-branch `feedback/history-diffs/`.
`mutate.operator: hyperagents` consumes that bundle through a Harbor-hosted
`InstalledMiniSweAgent` (`evolve-mutate-app:20260724-tools-mswe245`) with
`editable_mutate_agent_source: operators/mutate_agent`, so the mutate agent can
edit both `target/**` and `operators/**` (including its own seeded runtime under
`operators/mutate_agent/`). The mutation agent runs with `high` reasoning and
`max_tokens: 64000`.
`validate.operator: hyperagents` compiles all Python files under both `operators/**` and `target/**` before evaluation.
`gate.operator: parent_eligible` admits evaluated process candidates.
`evaluator.engine: harbor` runs the canonical black-box benchmark on the full
89-task `terminal-bench@2.0` dataset with a deterministic, `membership_sha256`-pinned
split of **50 Train / 19 Gate / 20 Sealed** (`seed: 0`, `sampling: static`,
`tasks_per_round: 19`, final Sealed anchor enabled).
Each candidate receives one trial on every Gate task.

The selected parent's Train rollout evidence is gathered on the 50-task Train
split before the child is produced, and every valid child is then evaluated on
all 19 frozen Gate tasks (with final Sealed anchor evaluation on the 20 Sealed
tasks). The evaluator is frozen with capacity for 10 workers; set
`EVOLVE_HARBOR_N_CONCURRENT_OVERRIDE=5` for a five-worker generation-1 smoke,
then omit the override for the full run.
Candidate execution uses Harbor's native task timeouts
(`agent_timeout_multiplier: 1`).

Build the workspace image once before running:

```bash
./scripts/setup_terminal_bench.sh hyperagents
```

## Operator Routing

`select: {operator: score_child_prop, config: {}}` resolves to [`library/select/score_child_prop.py`](../../library/select/score_child_prop.py).
`rollout: {operator: harbor, config: {...}}` resolves to [`library/rollout/harbor.py`](../../library/rollout/harbor.py) and uses the normalized collector from [`library/_shared/harbor/`](../../library/_shared/harbor/).
`analyze: {operator: trace_browser, config: {}}` resolves to [`library/analyze/trace_browser.py`](../../library/analyze/trace_browser.py).
`mutate: {operator: hyperagents, config: {...}}` resolves to [`library/mutate/hyperagents.py`](../../library/mutate/hyperagents.py).
`validate: {operator: hyperagents, config: {}}` resolves to [`library/validate/hyperagents.py`](../../library/validate/hyperagents.py).
`gate: {operator: parent_eligible, config: {}}` resolves to [`library/gate/parent_eligible.py`](../../library/gate/parent_eligible.py).
`record: {operator: hyperagents, config: {}}` resolves to [`library/record/hyperagents.py`](../../library/record/hyperagents.py).

Operator changes use natural stage semantics: they become active the next time
the changed operator is invoked. The prompt requires every proposal to include
a substantive target change; canonical evaluation remains frozen.
