# DarwinX on Terminal-Bench 2.0 (MiniSWE)

This recipe evolves the pinned MiniSWE checkout under `target/`.
The seed revision is `388da74aad620a384ab47669b17c52133e30e7c3`. One generation proposes one child.
All 50 Train tasks are used each generation. The evaluator owns the 19 Gate tasks and the final 20 Sealed tasks.
See the [method, operator mapping and differences from the original](../../docs/harness-search.md#darwinx).

Train screening uses three attempts per task. A positive gain within the regression budget triggers a review and an independent five-attempt preservation probe. Gate uses five attempts. Inspect `runs/gen-1/validate/promotion.json` and `record/node.json`.

## Quickstart

```bash
./scripts/setup_terminal_bench.sh darwinx
evolve init /path/to/darwinx-run --recipe darwinx
cd /path/to/darwinx-run
./evolve preflight .
./evolve run . --max-generations 1
```

