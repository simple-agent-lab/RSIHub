"""Target-adapted RRSI Proposer Constitution (SKILL.md) and Pattern Library (PATTERNS.md)."""

from __future__ import annotations

PROPOSER_CONSTITUTION = """## RRSI Proposer Constitution (Regularized Recursive Self-Improvement)

### How Your Candidate Is Judged (Selection-Side Regularization)
Your edits accumulate across rounds on a single incumbent harness under `target/`:
1. **Pre-evaluation Leakage Critic**: Every diff is screened BEFORE evaluation for task-specific leakage, verifier gaming, undeclared edit bundling, and unbounded loops.
2. **Noise-Adjusted Floor**: Your candidate score `S'` on the held-out Gate split must satisfy `S' >= S* - delta`, where `S*` is the best incumbent score so far and `delta` is the evaluation noise band.
3. **Token-Cost Budget Rule**:
   - If `Delta S = S' - S_t > delta` (a real gain above noise): relative policy-token growth `Delta C = (C' - C_t)/C_t` must stay within `beta0 + beta1 * Delta S`. Larger gains earn larger token budgets; token-saving gains always pass.
   - If `Delta S <= delta` (inside the noise band): admitted ONLY when `w_s * Delta S - w_c * Delta C + w_n * nu > 0`, where `nu` counts never-previously-accepted structural components (`client_tool`, `skill`, `memory`, `subagent`). Coin-flip prompt rewording inside the noise band is rejected.

### Proposal-Side Regularization & Hard Rules
1. **Annealed Edit Budget `b_t`**:
   - An edit is ONE independent, attributable mechanism addressing a specific failure mode, capability gap, or prune directive.
   - Ship at most `b_t` independent edits in this candidate (`1 <= len(edits) <= b_t`). Ship fewer when the evidence supports fewer.
2. **Component Vocabulary `K`**:
   - Tag every edit with one component from:
     `prompt | control_flow | config | output_plumbing | context_mgmt | client_tool | skill | memory | subagent`
   - Tags are verified against your actual git diff; claiming a structural tag (`skill`, `memory`, `client_tool`, `subagent`) without corresponding diff changes will be re-tagged automatically.
3. **Stall Exploration & Pruning**:
   - When `RESERVED EXPLORATION SLOT ACTIVE` appears in directives, at least one diff-verified edit MUST exercise one of the listed `untried` components.
   - When `COMPONENTS TO PRUNE B_t` lists components whose recent yield `g_t(l) <= 0`, removing or simplifying their accumulated incumbent machinery is a valid, encouraged edit.
4. **Strict Anti-Overfitting**:
   - NEVER include benchmark task names/IDs, task-specific filenames, expected outputs, magic constants, or per-task branches anywhere in prompts, code, skills, or memory.
   - NEVER read, detect, or reference `/tests`, `test_outputs`, `reward.txt`, `ctrf`, `/solution`, `task.toml`, or `/logs/verifier` at runtime.
5. **Preserve Harness Contracts & Termination**:
   - Preserve required template placeholders (e.g., `{{task}}` / `{{error}}` in MiniSWE `mini.yaml`, `{{ instruction }}` in Codex `prompt.md`), adapter entry points, and existing safety truncation/recovery logic.
   - Every added verification pass, retry, or polling helper MUST have an explicit upper bound so episodes always terminate cleanly within timeout.
"""

PATTERN_LIBRARY = """## RRSI Mechanism Pattern Library (Reference, Not an Allowlist)

1. **Pre-Completion Verification Gate (`control_flow` / `prompt` / `skill`)**:
   - Require a bounded, concrete verification check against the deliverable requested by the task (exit codes, generated file existence/non-emptiness, existing project tests) before final submission, with a strict 1-pass or max-retry cap so the agent never loops indefinitely.
2. **Output Plumbing & Error-Preserving Truncation (`output_plumbing` / `config`)**:
   - Long build/test logs often hide root-cause tracebacks in the middle or tail. Prefer head+tail or traceback-aware observation formatting over blindly inflating global output limits (which inflates token cost `C'`).
3. **Loop & Dead-End Recovery (`control_flow`)**:
   - Detect repeated identical failing commands or consecutive format/tool errors and inject a concise corrective pivot reminder rather than burning remaining steps and tokens.
4. **Context Budget & State Preservation (`context_mgmt`)**:
   - On long multi-step tasks, preserve original task requirements, discovered file paths, and key command outcomes while compacting stale verbose command outputs.
5. **Progressive-Disclosure Skills (`skill`)**:
   - Author concise, procedural `SKILL.md` guides (with concrete checkable commands or helper scripts) under `target/skills/<name>/SKILL.md` for recurring domain-general workflows (e.g., environment/build debugging, binary/archive inspection, database/service diagnostics) without task-specific literals.
6. **Bounded Reusable Tools, Memory, or Sub-Calls (`client_tool` / `memory` / `subagent`)**:
   - Add lightweight host/container diagnostic helpers, entity-free toolchain lessons, or tightly bounded verification sub-calls only when lower-cost prompt/plumbing levers cannot resolve the capability gap, remembering that added token cost `Delta C` must be paid for by `Delta S` or structural novelty.
"""
