# Supported recipes

Recipes are the public code-free configuration inventory. Each YAML file
selects its target, trusted evaluator, and named operators from
`library/<stage>/<name>.py`; the recipe README explains the workflow it
represents.

## Terminal-Bench 2.0 recipes (Codex & MiniSWE pairs)

| Method | Codex recipe | MiniSWE recipe |
| --- | --- | --- |
| A-Evolve | [aevolve](aevolve/README.md) | [aevolve_miniswe](aevolve_miniswe/README.md) |
| Agentic Harness Engineering (AHE) | [ahe_codex](ahe_codex/README.md) | [ahe](ahe/README.md) |
| GEPA | [gepa](gepa/README.md) | [gepa_miniswe](gepa_miniswe/README.md) |
| Hill Climb | [hill_climb_codex](hill_climb_codex/README.md) | [hill_climb](hill_climb/README.md) |
| HyperAgents | [hyperagents_codex](hyperagents_codex/README.md) | [hyperagents](hyperagents/README.md) |
| RRSI | [rrsi_codex](rrsi_codex/README.md) | [rrsi](rrsi/README.md) |
| Meta-Harness | [meta_harness_codex](meta_harness_codex/README.md) | [meta_harness](meta_harness/README.md) |
| DarwinX | [darwinx_codex](darwinx_codex/README.md) | [darwinx](darwinx/README.md) |
| ModularRSI | [modular_rsi_codex](modular_rsi_codex/README.md) | [modular_rsi](modular_rsi/README.md) |

[Search protocols, operator mappings and trial budgets](../docs/harness-search.md)

## Additional profiles

- [HyperAgents for DeepSeek Harness](hyperagents_dsh/README.md) (`hyperagents_dsh`, Terminal-Bench 2.0)

All 18 main Terminal-Bench 2.0 Codex and MiniSWE profiles use the full 89-task
`terminal-bench@2.0` benchmark with a deterministic, content-pinned split of
**50 Train / 19 Gate / 20 Sealed** (`seed: 0`, verified by `membership_sha256`
against [`docs/data/terminal-bench-2.0-split.json`](../docs/data/terminal-bench-2.0-split.json)).
`hyperagents_dsh` keeps the 30-task `terminal-bench-2-30-v1` subset. The setup
script downloads and verifies the source dataset and builds only the selected
recipe's pinned MiniSWE or Codex mutation-agent image:

```bash
./scripts/setup_terminal_bench.sh gepa
./scripts/run_recipe_demo.sh gepa
./scripts/setup_terminal_bench.sh hyperagents
./scripts/run_recipe_demo.sh hyperagents
```

Set `EVOLVE_ASSET_DIR` to place the reusable dataset outside the default
`.evolve-assets/terminal-bench-2.0` directory. Benchmark task images remain
dataset-owned and are managed by Harbor.

Development-only recipe fixtures live under `tests/fixtures/recipes/`.
