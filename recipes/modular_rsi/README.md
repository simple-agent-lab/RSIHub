# ModularRSI on Terminal-Bench 2.0 (MiniSWE)

This recipe evolves the pinned MiniSWE checkout under `target/`.
The seed revision is `388da74aad620a384ab47669b17c52133e30e7c3`. One generation proposes one child.
All 50 Train tasks are used each generation. The evaluator owns the 19 Gate tasks and the final 20 Sealed tasks.
See the [method, operator mapping and differences from the original](../../docs/harness-search.md#modularrsi).

Three attempts per Train task supply contrasts. Five independently scoped editors can propose changes. Each surviving edit receives a diff review and an execution check. Inspect `runs/gen-1/analyze/proposals.json`, `mutate/modules.json` and `mutate/integrated.json`. This recipe requires the Harbor runner.

## Quickstart

```bash
./scripts/setup_terminal_bench.sh modular_rsi
evolve init /path/to/modular_rsi-run --recipe modular_rsi
cd /path/to/modular_rsi-run
./evolve preflight .
./evolve run . --max-generations 1
```

