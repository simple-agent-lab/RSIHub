# AHE on Codex with Terminal-Bench 2.0

This recipe evolves a Codex harness rather than MiniSWE source. The candidate
surface includes `prompt.md`, `skills/**`, `codex.toml`, and the local plugin
under `plugins/evolve-target/**`. Its initial `SessionStart` hook injects
candidate-owned context, and every canonical evaluation installs the candidate
plugin into an isolated temporary `CODEX_HOME` before invoking Codex CLI.
The recipe selects each reusable operator by name and keeps its settings under
the corresponding nested `config` block.

Authentication may use an API key or an explicit Codex login file. After
`codex login`, export `CODEX_AUTH_JSON_PATH=/absolute/path/to/auth.json` (or put
that entry in the selected `ENV_FILE`); no home-directory credential lookup is
performed. The credential remains runtime state and is not copied into the
candidate genome.

The recipe uses the full 89-task `terminal-bench@2.0` dataset with the
deterministic, `membership_sha256`-pinned **50 Train / 19 Gate / 20 Sealed**
split recorded in [`docs/data/terminal-bench-2.0-split.json`](../../docs/data/terminal-bench-2.0-split.json);
workspace initialization verifies every task name and assignment against the
pinned digest.

Prepare the dataset and pinned image, then run:

```bash
./scripts/setup_terminal_bench.sh ahe_codex
./scripts/run_recipe_demo.sh ahe_codex
```

Each generation rolls out on the 50 Train tasks (`rollout: harbor`,
`task_sampling: head`), evaluates candidates on the 19 Gate tasks, and runs a
final anchor evaluation on the 20 Sealed tasks.

When Harbor uses Docker through Colima or Docker Desktop, keep the workspace,
dataset, and `EVOLVE_UV_CACHE_DIR` on a host path shared with the VM. Colima
shares `/Users` by default; macOS `/private/tmp` is not the same directory in
the VM, so verifier rewards written through a bind mount will not appear in a
workspace created there.
