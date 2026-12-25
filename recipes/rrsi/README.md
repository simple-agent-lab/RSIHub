# RRSI on Terminal-Bench 2.0 (MiniSWE Target)

This recipe implements **RRSI** (*Regularized Recursive Self-Improvement of Agent
Harnesses*, [arXiv:2609.24972](https://arxiv.org/abs/2609.24972)) over the pinned
`mini-swe-agent` target (`388da74aad620a384ab47669b17c52133e30e7c3`) on the full
89-task `terminal-bench@2.0` benchmark using RSIHub's deterministic
**50 Train / 19 Gate / 20 Sealed** split (`seed: 0`, pinned in
[`docs/data/terminal-bench-2.0-split.json`](../../docs/data/terminal-bench-2.0-split.json)).

## Round protocol

This is the [RRSI coding algorithm](https://github.com/google-research/rrsi/tree/59cfe486ba9048bc3016544b2f6213fef18bdd49) adapted to RSIHub's splits and harnesses. The upstream experiment uses Terminus-2, Terminal-Bench 2.1 and a separate transfer benchmark. Scores and compute budgets are specific to this protocol.

1. **Select and analyze.** Run the incumbent once on each of the 50 Train tasks. Rank tasks by mean reward. Digest the worst trial for each of the bottom 30 tasks and the best trial for each of the top six, without duplicating tasks. The analyzer reads messages, tool calls, observations, exceptions and verifier output. Its report covers failure modes, capability gaps and success habits. The diagnosis records which digests and synthesis used the model. Disabling deterministic fallback makes malformed responses fail analysis.
2. **Propose.** Two drafts share one frozen parent rollout, analysis and feedback bundle. Each proposer sees prior rounds and its own exploration directive. Both drafts finish before Gate runs. The driver stores the effective candidate count in `runs/gen-<generation>/fan-out`, including CLI overrides. Resuming preserves this count for started generations.
3. **Review.** The cosine schedule anneals the edit budget from four toward one. A three-round stall reserves one slot for untried components when available. The pruning window is four rounds. Each edit must declare a unique ID, component, hypothesis, target mode, predicted Train tasks and retroactive check. The Critic allows five repair rounds. A missing or invalid approval blocks evaluation. When the Critic uses the evolving MiniSWE harness, it runs the selected parent in a clean worktree.
4. **Validate on Train.** After syntax, template, leakage and budget checks, run the candidate on two tasks from the parent batch. Both must execute without exceptions and produce rewards. Zero reward is valid. Reuse those results and run the remaining 48 tasks. Store paired means and unmatched tasks in `validate/train-comparison.json`. The comparison requires complete matched trial counts across the batch. Train rewards measure prediction accuracy independently of the Gate score.
5. **Gate and record.** Run two trials per Gate task. Keep the highest-scoring admissible sibling, breaking ties in draft order. If neither qualifies, retain the incumbent. The final Sealed evaluation uses the best eligible Gate score and two trials per task.

A full round with two valid proposals uses 150 Train trials and 76 Gate trials, excluding initialization, Sealed, retries and analysis or editing calls. Start a fresh workspace for this protocol. Earlier single-trial results stay in their original workspaces.

## Selection and attribution

The initial Gate trials estimate the noise band once. Resample trials within each fixed task 2,000 times and set $\delta = 2\sqrt{2}\,\mathrm{sd}(\hat S)$. The estimate can be zero. The saved value in `runs/rrsi/calibration.json` governs both stall detection and admission. For a fixed band, set the same numeric `delta` in both mutate and gate configs.

- Require $S' \ge S^* - \delta$. Measure $C$ as mean input plus output tokens over non-exception trials from the archived evaluation index. Missing cost evidence blocks admission.
- For $\Delta S > \delta$, require relative token growth $\Delta C \le 0.10 + \beta_1 \Delta S$. The default $\beta_1 = 0.25 N$ uses the expected Gate trial count $N$. With 38 trials, $\beta_1=9.5$ and one extra pass increases the allowance by 25 percentage points.
- Within the band, require $-15\Delta C + 0.5\nu > 0$. Novelty $\nu$ indicates a structural component newly accepted into the incumbent lineage.
- Inspect `gate/rrsi_decision.json` for the cost sources and decision. The reconciled winner appears in `runs/rrsi/frontier.json` and `runs/rrsi/history.jsonl`. Each line in `runs/rrsi/attribution.jsonl` compares an edit's predictions with paired Train improvements and lists unexpected regressions. Unmeasured predictions are excluded from the hit-rate denominator. Edits in one proposal share the same outcome, so hit rates do not establish individual causal effects. Gate feedback contains aggregate counts only.

## Quickstart

```bash
./scripts/setup_terminal_bench.sh rrsi
evolve init /path/to/rrsi-run --recipe rrsi
cd /path/to/rrsi-run
./evolve preflight .
./evolve run . --max-generations 20 --children-per-gen 2
```
