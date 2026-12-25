# Harness search in RSIHub

These six [recipes](https://github.com/simple-agent-lab/RSIHub/blob/main/recipes/README.md) use the standard driver. The original methods differ in how they use experience, select edits and decide which behaviors to preserve. All code that controls the experiments stays outside the candidate surface.

| Stage | Meta-Harness | DarwinX | ModularRSI |
| --- | --- | --- | --- |
| select | Highest Train mean among valid parents | Confirmed lineage or complementary parents | Highest eligible Gate score, latest on ties |
| rollout | 2 trials per Train task | 3 trials per Train task | 3 trials per Train task |
| analyze | Searchable source and trace index, per-task leaders | Failure themes, self-contrasts, optional references and branch memory | Same-task diagnosis, semantic grouping and votes |
| mutate | One unrestricted harness proposal under `target/` | One additive edit or recombination | Independent edits, scope checks, reviews, smoke tests and integration |
| validate | Measure every child on Train | Train screen, reasoned promotion, preservation probe and second verdict | Execute the final composition on Train |
| frozen evaluation | 2 attempts per Gate task | 5 attempts per Gate task | 2 attempts per Gate task |
| gate | Keep all canonically eligible evaluations in the search population | Require promoted Train result and matched Gate gain within the regression budget | Require a complete paired measurement with nonnegative gain |
| record | Publish variant source, traces, scores and cost indicators | Retain lineage, steering status and lessons | Record attempted, integrated and retained module changes |

All six use the pinned [Terminal-Bench 2.0 split](data/terminal-bench-2.0-split.json), one child per generation and the same physical target per recipe pair. The operator runner uses the configured coding agent. The evaluated agent is either MiniSWE or the built-in Codex wrapper. Train always contains 50 tasks. Smoke checks and preservation probes resample Train tasks. The ordinary evaluator handles the 19 Gate tasks and the final 20 Sealed tasks. The driver chooses its final best eligible candidate using Gate scores. No proposal receives per-task Gate or Sealed feedback.

### Evidence and execution

Each Train comparison requires the configured number of distinct trials per task. Missing results, duplicate attempts and execution exceptions invalidate a batch even if the verifier left a numeric score. With the deadline rule enabled, a benchmark agent timeout with a missing or zero reward counts as a failure. The original trial logs remain unchanged. An explicit Harbor concurrency limit applies to the attempts across the selected tasks.

When the reviewer itself uses the evolving MiniSWE harness, each review runs from a fresh checkout of the selected parent. The candidate diff and results enter as evidence. The parent checkout is removed after the review.

## Meta-Harness

See the [paper](https://arxiv.org/abs/2603.28052) and [Terminal-Bench 2 reference implementation](https://github.com/stanford-iris-lab/meta-harness/tree/58628b7db8421af94e1cb1b23bb743e8451b200b/reference_examples/terminal_bench_2).

Each iteration starts from a writable parent. The proposer searches the indexed files in its workspace, can choose any archived implementation to copy from and can replace the architecture. The index exposes both per-task maxima and the best single harness by mean pass rate. A lower-scoring candidate can still own the best solution to one task.

- `runs/gen-N/analyze/history.json` lists each measured implementation available before that proposal. `frontier.json` maps tasks to their best variant. `parent-rerun.json` points to the fresh rollout of the selected parent. This rerun does not overwrite the original measurement.
- The seed source and trials live under `runs/gen-1/analyze/seed/`. A completed variant gets its own source tree and trials under `artifacts/generations/N/meta-harness/`. `record/variant.json` links the variant to its parent and records Train statistics. The source snapshot reads the tracked regular files in `target/` directly from the tagged Git tree. If the artifact path is occupied, the index points to a fresh directory.
- The implementation uses the standard Harbor trial representation, including trajectory events and verifier output, with a 64,000 character field limit. Full raw Harbor logs stay in the run directory. Ranking uses pass rate, while tokens are available for inspection.

The reference example runs its proposer on a Terminus-2 scaffold and searches all 89 tasks. Here the starting scaffold comes from the selected RSIHub recipe. Only Train trials enter the search index. One generation runs 200 Train trials and 38 Gate trials, excluding Genesis, retries and the final anchor.

## DarwinX

See the [paper](https://arxiv.org/abs/2608.07545) and [Beagle implementation](https://github.com/SalesforceAIResearch/Beagle/tree/73e112f892aefe6226e4ee7723f23ae849eeb13f/beagle/algorithms/darwinx).

For each task `t`, let `p(t)` denote its mean reward over repeated attempts. Define `d(t) = child(t) − parent(t)`, `g = sum(d)` and `R = sum(max(0, −d))`. Positive gain and `R ≤ regression_budget` are mandatory. Both budgets default to zero, in units of expected solves. A reliable solve means all trials pass. For a merge, every reliable solve of either parent must remain reliable. This condition holds even if the budget allows some regression.

1. Exploit the largest cumulative Train lineage gain or favor confirmed, less expanded branches with probability 0.5. Every third generation, try a pair whose reliable solves differ in both directions. Prefer larger unions, then more balanced unique contributions. The primary must be eligible. A measured specialist may donate its patch even when ineligible to steer. The driver still receives one Git parent. The donor diff is relative to their common ancestor. Clean patches are applied before editing. On conflict the proposer receives the primary and the donor diff to reconcile.
2. `analyze/evidence.json` contains Train failure themes, a focus group, population lessons and trial indices. An independent read-only analysis groups unresolved tasks by missing capability and proposes transferable changes. The driver samples a focus group proportionally to the number of member tasks. Mixed tasks use same-task contrasts. All-failure tasks use failure traces or optional successful references from `artifacts/user/darwinx-teachers.json`. Supply a JSON object keyed by Train task name, each value containing `reward` equal to 1 and a nonempty `trajectory_events` array. No teacher is called automatically.
3. The proposer makes one additive edit or combines donor behavior with the primary. `validate/promotion.json` records the metric, the first reasoned verdict and, when warranted, the independent probe. The probe resamples every Train task with positive parent, child or donor reward using five attempts. The baseline uses the fresh parent rates with archived reliable solves protected at 1. This prevents a noisy rerun from awarding gain for a recovered solve. Both decisions require numerical eligibility. Completed probes replace screening rates on retested tasks for subsequent selection, lineage gain and donor selection. A model cannot override the budget.
4. A completed but non-promoted variant still receives a frozen evaluation for archival and potential donation. `gate/darwinx.json` determines steering on matched Gate vectors. `record/node.json` keeps the lineage, coverage changes, failure themes and review lessons. Only Train information is copied to the next proposal.

This is a synchronous two-parent adaptation. The original distributed workers, rotating subsets, automatic teacher generation and N-way merges are outside the recipe. Every generation costs 300 Train screening trials, up to 250 additional probe trials and 95 Gate trials. The extra Gate confirmation is specific to this integration and makes promotion stricter than Train confirmation alone.

## ModularRSI

See [Sections 3.3–3.7](https://arxiv.org/abs/2609.14857) and the [upstream module implementation](https://github.com/IQuestLab/ModularRSI/tree/ed1e545bc60f050b404474e51ee18021777a0e23/src/harbor/agents/terminus_2_modular).

1. Freeze the parent for three trials per task. Diagnose mixed groups by comparing success and failure. For all-failure groups retrieve a previous Train success on that task if possible. Otherwise use failure-only evidence. Inspect all-success groups for avoidable work. `analyze/groups.json` records this routing.
2. Process ten tasks per analysis call. Verify trial references against the exact task and require both outcomes when available. A separate semantic consolidation pass groups equivalent findings for one function in one module. Each distinct task votes once per proposal. `analyze/proposals.json` contains up to ten ranked proposals per module.
3. Each editor starts at the identical parent in an isolated checkout. It sees its proposals, ownership rules and earlier module revisions. A module can supply conditional routines in `target/modular_rsi/<module>.json`. On MiniSWE it may also edit bodies of supported existing `DefaultAgent` methods. The scope check rejects additions to unrelated paths, signature changes, imports and changes to other methods. These are the five responsibilities.

| Module | Responsibility | Editable MiniSWE methods when present |
| --- | --- | --- |
| `agent_loop` | Plan, act and recover | `run`, `step` |
| `tools` | Construct and check tool calls | `execute_actions`, `execute_action` |
| `observation` | Filter environmental feedback | `get_observation`, `format_observation` |
| `context_mgmt` | Retain and retrieve history | `add_message`, `add_messages`, `get_messages` |
| `verification` | Judge completion | `is_done`, `check_completion` |

4. Rebuild each change from the parent. Check the policy schema, syntax and ownership, review the actual diff for generality, then run two sampled Train tasks for execution errors. An ordinary zero reward is valid for this check. Rejected edits stay outside the integrated checkout.
5. Combine retained edits, review the combined diff and inspect execution traces for conflicts. The integration pass can retire a module update or merge redundant routines under existing names. Revised combinations undergo fresh checks. `mutate/modules.json`, `mutate/integrated.json` and `record/modules.json` distinguish proposed, integrated and retained changes. A rejected composition leaves the checkout unchanged and records the reason in `mutate/integration-rejection.json`. If no module survives, the driver records no proposal.
6. Re-run all 50 Train tasks on the final composition, then apply the frozen evaluation and matched Gate comparison. A full generation uses 300 Train trials, up to 14 additional smoke trials and 38 Gate trials.

The paper evolves five Terminus-2 lineages for several epochs on an external dataset and uses a separate task-aware function composer. This implementation resets the isolated branches to the selected parent at each generation. Editors run serially in independent worktrees. The host renders conditional routines into the MiniSWE system template or Codex prompt. The acting model selects relevant routines in context. There is no separate routing model or binary-level modification of the installed Codex CLI. The integration pass uses the sampled joint traces before the full Train validation.

## Offline verification

`tests/test_harness_search.py` checks individual rules. The slow fixture exercises the actual driver, worktrees, stage boundaries, patch import, archive and verification with synthetic Harbor results. It blocks network access and does not measure benchmark performance.

```bash
uv run --frozen pytest -q tests/test_harness_search.py
uv run --frozen pytest -q --run-slow tests/test_recipe_full_cycle.py -k 'meta_harness or darwinx or modular_rsi'
```
