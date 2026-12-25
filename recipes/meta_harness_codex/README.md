# Meta-Harness on Terminal-Bench 2.0 (Codex)

This recipe evolves the built-in Codex wrapper, prompt and supporting files under `target/`.
One generation proposes one child.
All 50 Train tasks are used each generation. The evaluator owns the 19 Gate tasks and the final 20 Sealed tasks.
See the [method, operator mapping and differences from the original](../../docs/harness-search.md#meta-harness).

The proposer can inspect prior harness trees and Train trials, including low-scoring variants. Start at `runs/gen-1/analyze/history.json` and `frontier.json`. Each task runs twice.

## Quickstart

```bash
./scripts/setup_terminal_bench.sh meta_harness_codex
evolve init /path/to/meta_harness_codex-run --recipe meta_harness_codex
cd /path/to/meta_harness_codex-run
./evolve preflight .
./evolve run . --max-generations 1
```

