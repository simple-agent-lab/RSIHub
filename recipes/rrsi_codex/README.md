# RRSI on Terminal-Bench 2.0 (Built-in Codex Target)

This recipe applies **RRSI** (*Regularized Recursive Self-Improvement of Agent
Harnesses*, [arXiv:2609.24972](https://arxiv.org/abs/2609.24972)) to RSIHub's
built-in Codex target (`seed: builtin-codex`, evolving `target/prompt.md`,
`target/skills/**`, `target/plugins/**`, and `target/agent.py`) on the full
89-task `terminal-bench@2.0` dataset with the deterministic **50 Train / 19 Gate /
20 Sealed** split (`seed: 0`, recorded in
[`docs/data/terminal-bench-2.0-split.json`](../../docs/data/terminal-bench-2.0-split.json)).

## Round protocol

This recipe uses the [same round protocol and admission rules as the MiniSWE recipe](../rrsi/README.md#round-protocol). The editable harness is the built-in Codex target. Both candidates share one frozen parent analysis over 50 Train tasks. Each proposal declares its predicted Train tasks and must pass Critic review within five repair rounds. The two smoke trials count toward the candidate's 50 paired Train trials.

Gate evaluates 19 tasks twice per candidate. The initial Gate trials calibrate the noise band. A 38-trial Gate yields a cost slope of 9.5. Both drafts finish before either Gate result becomes available. See the [selection and attribution artifacts](../rrsi/README.md#selection-and-attribution) for the exact measurements and tie rule. The best eligible Gate version receives two trials on each Sealed task. Start a fresh workspace when switching to this protocol.

## Quickstart

```bash
./scripts/setup_terminal_bench.sh rrsi_codex
evolve init /path/to/rrsi-codex-run --recipe rrsi_codex
cd /path/to/rrsi-codex-run
./evolve preflight .
./evolve run . --max-generations 20 --children-per-gen 2
```
