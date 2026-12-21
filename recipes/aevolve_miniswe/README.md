# A-Evolve for MiniSWE

This recipe runs the A-Evolve workspace-mutation loop (`A-EVO-Lab/a-evolve`,
arXiv:2602.00359) on the pinned `mini-swe-agent` candidate
(`388da74aad620a384ab47669b17c52133e30e7c3`) over the full 89-task
Terminal-Bench 2.0 benchmark (`terminal-bench@2.0`) with the deterministic
50 Train / 19 Gate / 20 Sealed split (`seed: 0`, verified by `membership_sha256`).

Unlike the Codex profile (`aevolve`), `CandidateMiniSweAgent` natively consumes
all three A-Evolve workspace layers, so this recipe enables prompts, skills,
and memory together:

- **Prompts**: `target/src/minisweagent/config/mini.yaml` (preserving `{{task}}`)
- **Skills**: `target/skills/*/SKILL.md` (with valid YAML frontmatter)
- **Memory**: top-level `target/memory/*.jsonl` (validated JSONL object entries)

During Train rollout only (`task_sampling: epoch_shuffle`), Harbor exposes
`EVOLVE_SKILL_DRAFTS_DIR=/logs/agent/skill-drafts` so the MiniSWE solver may
optionally emit reusable skill drafts that are redacted and harvested into
`runs/gen-<N>/rollout/skill-drafts/`. `analyze: failure_patterns` clusters
execution outcomes and `mutate: aevolve` (`enforce_layer_scope: true`) updates
only enabled layers before non-regression Gate validation (`gate: hillclimb`,
`strict: false`) and latest-tie greedy selection (`select: greedy`,
`tie_break: latest`).

Prepare and run the shared pinned Terminal-Bench 2.0 dataset:

```bash
./scripts/setup_terminal_bench.sh aevolve_miniswe
./scripts/run_recipe_demo.sh aevolve_miniswe
```
