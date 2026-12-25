# Meta-Harness on Terminal-Bench 2.0 (MiniSWE)

This recipe evolves the pinned MiniSWE checkout under `target/`.
The seed revision is `388da74aad620a384ab47669b17c52133e30e7c3`. One generation proposes one child.
All 50 Train tasks are used each generation. The evaluator owns the 19 Gate tasks and the final 20 Sealed tasks.
See the [method, operator mapping and differences from the original](../../docs/harness-search.md#meta-harness).

The proposer can inspect prior harness trees and Train trials, including low-scoring variants. Start at `runs/gen-1/analyze/history.json` and `frontier.json`. Each task runs twice.

## Quickstart

```bash
./scripts/setup_terminal_bench.sh meta_harness
evolve init /path/to/meta_harness-run --recipe meta_harness
cd /path/to/meta_harness-run
./evolve preflight .
./evolve run . --max-generations 1
```

