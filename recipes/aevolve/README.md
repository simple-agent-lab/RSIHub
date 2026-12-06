# A-Evolve

This recipe maps the default `AEvolveEngine` workspace-mutation loop from
`A-EVO-Lab/a-evolve` (arXiv:2602.00359) onto RSIHub's operator protocol.

Each generation traverses the Train split without repetition via
`task_sampling: epoch_shuffle`. During Train rollout only, Harbor exposes
`EVOLVE_SKILL_DRAFTS_DIR=/logs/agent/skill-drafts` so the Solver may optionally
record concise reusable skill drafts, which are redacted and harvested into
`runs/gen-<N>/rollout/skill-drafts/`. The default `analyze: failure_patterns`
stage pairs execution trajectories with verifier outcomes, and `mutate: aevolve`
reviews accepted-lineage case summaries, analyze feedback, and collected draft
skills to edit only enabled workspace layers (`target/prompt.md` and
`target/skills/**`) under `enforce_layer_scope: true`. Any edit outside enabled
layers or violating prompt placeholders, `SKILL.md` YAML frontmatter, or
`memory/*.jsonl` JSONL syntax is rejected before Gate. Holdout validation uses
non-regression gating (`gate: hillclimb` with `strict: false`) paired with
`select: greedy` (`tie_break: latest`), mirroring official single-HEAD rollback
on regression.

The mapping is:

| A-Evolve responsibility | RSIHub implementation |
| --- | --- |
| traverse Train split in batches | `rollout: harbor` (`task_sampling: epoch_shuffle`) |
| solver-side skill drafting (Train only) | `collect_skill_drafts: true` + `EVOLVE_SKILL_DRAFTS_DIR` -> `rollout/skill-drafts/*.md` |
| verifier-grounded observation & failure clustering | `analyze: failure_patterns` (optional unsupervised mode: `analyze: trajectory_only` + `mutate.trajectory_only: true`) |
| distill patterns, verify drafts & mutate workspace | `mutate: aevolve` (`enforce_layer_scope: true`) |
| LLM with workspace shell access | Harbor mutate runner |
| workspace layers | `target/prompt.md`, `target/skills/**` (`target/memory/**` supported for memory-capable targets) |
| Git snapshots | generation tags |
| holdout non-regression validation & rollback | disjoint gate split + `gate: hillclimb (strict: false)` + `select: greedy (tie_break: latest)` |

Notes & optional modes:

- **Unsupervised / behavior-only mode**: switch `analyze` to `trajectory_only`
  and set `mutate.config.trajectory_only: true` to run the read-only trajectory
  judge without exposing verifier rewards or labels.
- **Memory evolution**: the built-in Codex target consumes its prompt and
  skills, not `memory/*.jsonl`, so this recipe keeps `evolve_memory: false`.
  Targets that load `memory/*.jsonl` (such as `CandidateMiniSweAgent`) can set
  `evolve_memory: true` and get strict JSONL validation automatically.
- **Zero Gate/Sealed contamination**: `EVOLVE_SKILL_DRAFTS_DIR` is injected
  only during Train rollout when `collect_skill_drafts: true`, never during
  Gate or Sealed evaluation.

Prepare and run the shared pinned Terminal-Bench 2.0 dataset:

```bash
./scripts/setup_terminal_bench.sh aevolve
./scripts/run_recipe_demo.sh aevolve
```
