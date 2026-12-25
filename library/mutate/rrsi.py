"""RRSI regularized proposer with annealed L0 edit budget, exploration/pruning directives, and Critic repair."""

from __future__ import annotations

import json
import os
import re
import subprocess
from dataclasses import replace
from pathlib import Path
from typing import Any

from evolve.agent import AgentCommandError
from evolve.archive import archive_path, merged_rows
from evolve.config import experiment_int
from evolve.frozen import sdk
from evolve.frozen.config import integer, number, string
from evolve.frozen.interfaces import MutateOperator, MutateResult, OperatorContext
from evolve.patching import create_candidate_patch, load_surface_policy, patch_parent_ref
from library._methods_shared.harness_search.edit import review_checkout
from library._methods_shared.rrsi import (
    PATTERN_LIBRARY,
    PROPOSER_CONSTITUTION,
    History,
    K,
    build_critic_prompt,
    changed_files_in_diff,
    classify_diff,
    edit_budget,
    ensure_frontier_initialized,
    exploration,
    load_scoreboard,
    normalize,
    parse_critic_verdict,
    parse_genid_round,
    precheck,
    read_json_safe,
    resolve_noise_band_delta,
    rrsi_state_dir,
    snapshot_before_round,
    stall_flag,
    write_json_atomic,
)
from library._shared.artifacts import render_artifact_guidance
from library._shared.runners import run_agent, run_readonly_agent, runner_name
from library.mutate._config import WORKSPACE_CONFIG
from library.mutate._support.workspace import workspace_contract

PROPOSAL_FILE = Path("target/.rrsi-proposal.json")
PROPOSAL_START = "<RRSI_PROPOSAL>"
PROPOSAL_END = "</RRSI_PROPOSAL>"
CRITIC_RESPONSE_FILE = "rrsi-critic-verdict.json"

CONFIG = WORKSPACE_CONFIG.extend(
    {
        "prompt_path": string(description="Checkout-relative path to the primary target prompt/config file."),
        "skills_dir": string(description="Checkout-relative path to the target skills directory."),
        "memory_dir": string(description="Checkout-relative path to the target memory directory."),
        "horizon": integer(
            minimum=1,
            description="Annealing horizon T for edit_budget b_t (defaults to experiment.max_generations or 20).",
        ),
        "b_min": integer(
            default=1,
            minimum=1,
            description="Minimum independent edits per candidate at the end of annealing.",
        ),
        "b_max": integer(
            default=4,
            minimum=1,
            description="Maximum independent edits per candidate at the start of annealing.",
        ),
        "stall_window": integer(
            default=3,
            minimum=1,
            description="Stall window w for sigma_t = 1[S_t - S_{t-w} <= delta].",
        ),
        "m_draft": integer(
            default=1,
            minimum=0,
            description="Candidate slots reserved for untried components U_t when stalled.",
        ),
        "n_prune": integer(
            default=4,
            minimum=1,
            description="Window of rounds for recent yield g_t(l) and prune set B_t.",
        ),
        "delta": number(
            minimum=0.0,
            description="Noise band delta (omit to use auto-calibrated gen/0 bootstrap delta).",
        ),
        "delta_z": number(
            default=2.0,
            minimum=0.1,
            description="Standard-deviation multiplier z when calibrating delta from gen/0.",
        ),
        "repair_rounds": integer(
            default=5,
            minimum=0,
            maximum=5,
            description="Maximum pre-evaluation Critic -> Proposer bounded repair iterations.",
        ),
        "critic_mode": string(
            default="auto",
            choices=("auto", "on", "off"),
            description="Pre-evaluation LLM Critic mode ('auto' runs deterministic + LLM in Harbor, 'off' deterministic only).",
        ),
        "critic_model": string(description="Optional model override for the LLM Critic."),
        "critic_timeout_s": number(
            default=600.0,
            minimum=1.0,
            description="Timeout in seconds for each read-only LLM Critic review.",
        ),
        "proposal_policy": string(
            default="strict",
            choices=("strict", "best_effort"),
            description="Whether missing target/.rrsi-proposal.json bounces/fails ('strict') or synthesizes a 1-edit tag from diff ('best_effort').",
        ),
    }
)


def _safe_usage(usage: object) -> dict[str, Any]:
    if not isinstance(usage, dict):
        return {"usd": 0}
    out = dict(usage)
    usd = out.get("usd", 0)
    out["usd"] = usd if isinstance(usd, (int, float)) and not isinstance(usd, bool) else 0
    return out


def _merge_usage(acc: dict[str, Any], cur: dict[str, Any]) -> dict[str, Any]:
    merged = dict(acc)
    for key in ("usd", "wall_s", "input_tokens", "cache_tokens", "output_tokens"):
        v1 = acc.get(key)
        v2 = cur.get(key)
        if (
            isinstance(v1, (int, float))
            and not isinstance(v1, bool)
            and isinstance(v2, (int, float))
            and not isinstance(v2, bool)
        ):
            merged[key] = v1 + v2
        elif v1 is None and isinstance(v2, (int, float)) and not isinstance(v2, bool):
            merged[key] = v2
    return _safe_usage(merged)


def _git_diff_with_untracked(checkout: Path, parent_ref: str) -> str:
    tracked = subprocess.run(
        ["git", "-C", str(checkout), "diff", parent_ref, "--", "target", "operators"],
        capture_output=True,
        text=True,
        check=False,
    ).stdout
    untracked_proc = subprocess.run(
        ["git", "-C", str(checkout), "ls-files", "--others", "--exclude-standard", "--", "target", "operators"],
        capture_output=True,
        text=True,
        check=False,
    )
    parts = [tracked.rstrip("\n")] if tracked.strip() else []
    for rel in sorted(line.strip() for line in untracked_proc.stdout.splitlines() if line.strip()):
        if Path(rel) == PROPOSAL_FILE:
            continue
        full = checkout / rel
        if not full.is_file() or full.is_symlink():
            continue
        try:
            body = full.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            continue
        header = [
            f"diff --git a/{rel} b/{rel}",
            "new file mode 100644",
            "--- /dev/null",
            f"+++ b/{rel}",
            f"@@ -0,0 +{len(body)} @@",
            *[f"+{line}" for line in body],
        ]
        parts.append("\n".join(header))
    return ("\n".join(parts) + "\n") if parts else ""


def _train_task_ids_from_rollout(run_dir: Path) -> list[str]:
    raw = read_json_safe(run_dir / "rollout" / "cases.json")
    cases = raw if isinstance(raw, list) else (raw.get("cases") if isinstance(raw, dict) else [])
    if not isinstance(cases, list):
        return []
    return sorted(
        {
            str(item.get("task_name") or item.get("task_id") or "").strip()
            for item in cases
            if isinstance(item, dict) and str(item.get("task_name") or item.get("task_id") or "").strip()
        }
    )


def _consume_proposal(
    checkout: Path,
    agent_output: str,
    diff: str,
    *,
    policy: str,
    train_task_ids: list[str],
) -> tuple[dict[str, Any] | None, list[str]]:
    """Extract and remove ``target/.rrsi-proposal.json`` (or fallback tags), normalizing edit components against ``diff``."""
    proposal_path = checkout / PROPOSAL_FILE
    raw_obj: dict[str, Any] | None = None
    parse_errors: list[str] = []

    if proposal_path.exists() or proposal_path.is_symlink():
        if proposal_path.is_symlink():
            proposal_path.unlink()
            parse_errors.append("target/.rrsi-proposal.json must not be a symlink")
        else:
            try:
                text = proposal_path.read_text(encoding="utf-8")
                parsed = json.loads(text)
                if isinstance(parsed, dict):
                    raw_obj = parsed
                else:
                    parse_errors.append("target/.rrsi-proposal.json must contain a JSON object")
            except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
                parse_errors.append(f"malformed target/.rrsi-proposal.json: {exc}")
            finally:
                proposal_path.unlink(missing_ok=True)

    if raw_obj is None and PROPOSAL_START in agent_output and PROPOSAL_END in agent_output:
        inner = agent_output.split(PROPOSAL_START, 1)[1].split(PROPOSAL_END, 1)[0].strip()
        try:
            parsed = json.loads(inner)
            if isinstance(parsed, dict):
                raw_obj = parsed
        except json.JSONDecodeError as exc:
            parse_errors.append(f"malformed <RRSI_PROPOSAL> block: {exc}")

    if raw_obj is None:
        if policy == "strict":
            return None, parse_errors or ["missing target/.rrsi-proposal.json declaration"]
        if not diff.strip():
            return None, ["no harness changes produced"]
        inferred = classify_diff(diff)
        files = changed_files_in_diff(diff)
        return (
            {
                "summary": f"Auto-inferred {inferred} edit across {', '.join(files[:4]) or 'target'}",
                "synthesized_manifest": True,
                "retagged": [],
                "edits": [
                    {
                        "id": "C1",
                        "declared_component": inferred,
                        "component": inferred,
                        "hypothesis": f"Improve {inferred} handling on recurring train failures.",
                        "targets_mode": "auto_inferred",
                        "predicted_affected": [],
                    }
                ],
            },
            [],
        )

    raw_edits = raw_obj.get("edits")
    if not isinstance(raw_edits, list) or not raw_edits:
        if policy == "strict":
            return None, ["proposal 'edits' must be a non-empty array"]
        inferred = classify_diff(diff)
        raw_edits = [
            {
                "id": "C1",
                "component": inferred,
                "hypothesis": str(raw_obj.get("summary") or f"Improve {inferred} mechanism"),
                "targets_mode": "auto_inferred",
                "predicted_affected": [],
            }
        ]

    if policy == "strict":
        seen = set()
        for idx, item in enumerate(raw_edits, start=1):
            if not isinstance(item, dict):
                parse_errors.append(f"edit {idx} must be an object")
                continue
            for key in ("id", "component", "hypothesis", "targets_mode", "retroactive_check"):
                if not isinstance(item.get(key), str) or not item[key].strip():
                    parse_errors.append(f"edit {idx} requires a non-empty {key}")
            edit_id = str(item.get("id", "")).strip()
            if edit_id in seen:
                parse_errors.append(f"duplicate edit id: {edit_id}")
            seen.add(edit_id)
            if str(item.get("component", "")).strip().lower() not in K:
                parse_errors.append(f"edit {idx} requires a recognized component")
            predicted = item.get("predicted_affected")
            if (
                not isinstance(predicted, list)
                or not predicted
                or any(not isinstance(task, str) or task.strip() not in train_task_ids for task in predicted)
            ):
                parse_errors.append(f"edit {idx} predicted_affected must name tasks from the current Train rollout")
        if parse_errors:
            return None, parse_errors

    normalized_edits: list[dict[str, Any]] = []
    retagged: list[dict[str, str]] = []
    for idx, item in enumerate(raw_edits, start=1):
        if not isinstance(item, dict):
            continue
        edit_id = str(item.get("id") or f"C{idx}").strip()
        declared = str(item.get("component") or "").strip().lower()
        real_comp = normalize(declared, diff)
        if declared and declared != real_comp:
            retagged.append({"id": edit_id, "declared": declared, "normalized": real_comp})
        pred_raw = item.get("predicted_affected")
        preds = [str(p).strip() for p in pred_raw if str(p).strip()] if isinstance(pred_raw, list) else []
        normalized_edits.append(
            {
                "id": edit_id,
                "declared_component": declared or None,
                "component": real_comp,
                "hypothesis": str(item.get("hypothesis") or raw_obj.get("summary") or f"{real_comp} improvement"),
                "targets_mode": str(item.get("targets_mode") or "unspecified"),
                "why_not_lower_lever": str(item.get("why_not_lower_lever") or ""),
                "trigger_condition": str(item.get("trigger_condition") or ""),
                "predicted_affected": list(dict.fromkeys(preds)),
                "retroactive_check": str(item.get("retroactive_check") or ""),
                "regression_risk": str(item.get("regression_risk") or ""),
            }
        )

    if not normalized_edits:
        return None, ["proposal contained no valid edit entries"]

    return (
        {
            "summary": str(raw_obj.get("summary") or normalized_edits[0]["hypothesis"]),
            "synthesized_manifest": False,
            "retagged": retagged,
            "edits": normalized_edits,
        },
        [],
    )


def _should_use_llm_critic(critic_mode: str, runner: str) -> bool:
    mode = (critic_mode or "auto").strip().lower()
    if mode == "off":
        return False
    if mode == "on":
        return True
    if os.environ.get("EVAL_STUB") == "1":
        return False
    return runner == "harbor"


def _build_proposer_prompt(
    checkout: Path,
    observation: str,
    ctx: OperatorContext,
    *,
    directives: dict[str, Any],
    report: dict[str, Any],
    digests: list[dict[str, Any]],
    history_rows: list[dict[str, Any]],
    scoreboard: list[dict[str, Any]],
    repair_brief: dict[str, Any] | None = None,
) -> str:
    budget = int(directives["b_t"])
    explore = directives["explore"]
    prune_set = directives["prune_set"]
    variant = directives["variant"]
    round_t = directives["t"]
    fan_out = directives["fan_out"]

    proposal_schema = {
        "summary": "one-line summary of candidate mechanism",
        "edits": [
            {
                "id": "C1",
                "component": " | ".join(K),
                "hypothesis": "one sentence explaining the mechanism and why it moves the score",
                "targets_mode": "failure_mode / capability_gap / prune component targeted",
                "why_not_lower_lever": "why a simpler lever is insufficient (or why prompt prose is the right lever)",
                "trigger_condition": "exact bounded condition under which this mechanism activates",
                "predicted_affected": ["concrete-train-task-id"],
                "retroactive_check": "(corrective) ... (preservative) ... (transfer) ...",
                "regression_risk": "what could regress outside predicted_affected and how you guarded against it",
            }
        ],
    }

    experiment = Path("/app/task/workspace") if runner_name(ctx) == "harbor" else ctx.workspace
    sections = [
        f"# RRSI Regularized Harness Proposer — Round {round_t}, Variant {variant} (of {fan_out})",
        "",
        PROPOSER_CONSTITUTION.strip(),
        "",
        PATTERN_LIBRARY.strip(),
        "",
        workspace_contract(checkout, ctx.config).strip(),
        "",
        render_artifact_guidance(ctx, experiment).strip(),
        "",
        "## This Round's Regularization Directives",
        f"- **Annealed Edit Budget (`b_t`)**: At most **`{budget}`** independent edit(s) in this candidate (`1 <= len(edits) <= {budget}`).",
        f"- **Stall Flag (`sigma_t`)**: `{directives['sigma_t']}` | **Best Score (`S*`)**: `{directives['S_star']}` | **Noise Band (`delta`)**: `{directives['delta']}`",
        f"- **Exploration Directive (`E_t`)**: {explore['text']}",
        f"- **Components to Prune (`B_t`, recent yield <= 0)**:\n```json\n{json.dumps(prune_set, ensure_ascii=False, indent=2)}\n```",
        "",
        "## Cumulative Edit History (`L_t`, measured outcomes & negative evidence)",
        f"```json\n{json.dumps(history_rows, ensure_ascii=False, indent=2)}\n```",
        "",
        "## Prediction Attribution Scoreboard (prior predictions vs observed flips)",
        f"```json\n{json.dumps(scoreboard, ensure_ascii=False, indent=2)}\n```",
        "",
        "## Train rollout statistics",
        observation.strip(),
        "Allowed task IDs for predicted_affected: " + json.dumps(_train_task_ids_from_rollout(ctx.run_dir)),
        "",
        "## Three-Lens Analysis Report (`F_t`)",
        f"```json\n{json.dumps(report, ensure_ascii=False, indent=2)}\n```",
        "",
        "## Per-Task Digests Summary (evidence anchors)",
        f"```json\n{json.dumps(digests, ensure_ascii=False, indent=2)}\n```",
        "",
        "## Required Submission Contract (`target/.rrsi-proposal.json`)",
        "1. Implement your harness edit(s) under `target/` respecting the mutable surface and offline syntax/test checks.",
        f"2. Write your structured edit declaration JSON to `{PROPOSAL_FILE.as_posix()}` (the runner extracts and removes this control file automatically before evaluation):",
        f"```json\n{json.dumps(proposal_schema, indent=2)}\n```",
    ]
    if repair_brief is not None:
        sections.extend(
            [
                "",
                "## CRITIC REPAIR ROUND — MUST RESOLVE BEFORE EVALUATION",
                "Your previous edits for this candidate are ALREADY present in the working tree. "
                "The pre-evaluation Critic / budget validator rejected the submission for the reasons below. "
                "Fix ONLY what is required to resolve every objection (remove any task-specific/verifier literal, "
                "reduce bundled edits to `<= b_t`, satisfy the reserved exploration slot if active, and update "
                f"`{PROPOSAL_FILE.as_posix()}`):",
                f"```json\n{json.dumps(repair_brief, ensure_ascii=False, indent=2)}\n```",
            ]
        )
    return "\n".join(sections) + "\n"


class RrsiMutate(MutateOperator):
    """Run RRSI's regularized proposer and pre-evaluation Critic with bounded repair."""

    def mutate(self, checkout: Path, observation: str, ctx: OperatorContext) -> MutateResult:
        parent_ref = patch_parent_ref(checkout, ctx)
        surface = load_surface_policy(checkout)
        runner = runner_name(ctx)

        rows = merged_rows(archive_path(ctx.workspace)) if archive_path(ctx.workspace).is_file() else []
        frontier = ensure_frontier_initialized(ctx.workspace, rows)
        delta_cfg = ctx.config.get("delta")
        delta, _cal = resolve_noise_band_delta(
            ctx.workspace,
            rows,
            configured_delta=float(delta_cfg)
            if isinstance(delta_cfg, (int, float)) and not isinstance(delta_cfg, bool)
            else None,
            delta_z=float(ctx.config.get("delta_z", 2.0)),
        )

        round_t, variant_idx, variant_label = parse_genid_round(ctx.genid)
        if round_t < 0:
            round_t = 0
        horizon_cfg = ctx.config.get("horizon")
        horizon = (
            int(horizon_cfg)
            if isinstance(horizon_cfg, int) and not isinstance(horizon_cfg, bool)
            else max(1, experiment_int(ctx.workspace, "max_generations", 20))
        )
        fan_out = max(ctx.fan_out, variant_idx + 1)

        b_min = int(ctx.config.get("b_min", 1))
        b_max = max(b_min, int(ctx.config.get("b_max", 4)))
        budget = edit_budget(round_t, horizon, b_min, b_max)

        _inc_before, s_star, traj_scores = snapshot_before_round(frontier, round_t)
        w = int(ctx.config.get("stall_window", 3))
        sigma = stall_flag(traj_scores, round_t, w, delta)

        state_dir = rrsi_state_dir(ctx.workspace)
        history = History(state_dir / "history.jsonl")
        tried = history.tried(before_round=round_t)
        m_draft = int(ctx.config.get("m_draft", 1))
        explore = exploration(
            round_t,
            sigma,
            tried,
            m_draft,
            variant_index=variant_idx,
            fan_out=fan_out,
        )
        n_prune = int(ctx.config.get("n_prune", 4))
        prune = history.prune_set(round_t, n_prune)
        history_rows = history.render(40, before_round=round_t)
        scoreboard = load_scoreboard(ctx.workspace, limit=20, before_round=round_t)

        directives = {
            "t": round_t,
            "horizon": horizon,
            "genid": str(ctx.genid),
            "variant": variant_label,
            "variant_index": variant_idx,
            "fan_out": fan_out,
            "b_t": budget,
            "sigma_t": sigma,
            "tried": sorted(tried),
            "explore": explore,
            "prune_set": prune,
            "delta": delta,
            "S_star": s_star,
        }
        mutate_dir = ctx.run_dir / "mutate"
        write_json_atomic(mutate_dir / "directives.json", directives)
        write_json_atomic(ctx.run_dir / "feedback" / "rrsi-directives.json", directives)

        report = read_json_safe(ctx.run_dir / "analyze" / "analysis_report.json")
        report = (
            report if isinstance(report, dict) else {"failure_modes": [], "capability_gaps": [], "success_habits": []}
        )
        digests = read_json_safe(ctx.run_dir / "analyze" / "digests.json")
        digests = digests if isinstance(digests, list) else []

        train_task_ids = _train_task_ids_from_rollout(ctx.run_dir)
        repair_rounds = max(0, int(ctx.config.get("repair_rounds", 5)))
        proposal_policy = str(ctx.config.get("proposal_policy") or "strict")
        critic_mode = str(ctx.config.get("critic_mode") or "auto")
        critic_timeout_s = float(ctx.config.get("critic_timeout_s", 600.0))
        use_llm_critic = _should_use_llm_critic(critic_mode, runner)

        total_usage: dict[str, Any] = {"usd": 0}
        repair_brief: dict[str, Any] | None = None
        repair_log: list[dict[str, Any]] = []
        final_proposal: dict[str, Any] | None = None
        final_critic: dict[str, Any] = {"verdict": "accept", "reasons": [], "risk_notes": []}

        for attempt in range(0, 1 + repair_rounds):
            prompt = _build_proposer_prompt(
                checkout,
                observation,
                ctx,
                directives=directives,
                report=report,
                digests=digests,
                history_rows=history_rows,
                scoreboard=scoreboard,
                repair_brief=repair_brief,
            )
            (mutate_dir / ("prompt.md" if attempt == 0 else f"prompt-repair-{attempt}.md")).write_text(
                prompt, encoding="utf-8"
            )

            attempt_ctx = (
                ctx if attempt == 0 else replace(ctx, run_dir=mutate_dir / "repair_attempts" / f"attempt-{attempt}")
            )
            agent_res = run_agent(checkout, prompt, attempt_ctx)
            total_usage = _merge_usage(total_usage, _safe_usage(agent_res.usage))

            # Clean control file BEFORE computing candidate git diff
            diff_preview = _git_diff_with_untracked(checkout, parent_ref)
            proposal, prop_errors = _consume_proposal(
                checkout,
                agent_res.output,
                diff_preview,
                policy=proposal_policy,
                train_task_ids=train_task_ids,
            )
            diff = _git_diff_with_untracked(checkout, parent_ref)
            (mutate_dir / "diff.patch").write_text(diff, encoding="utf-8")

            objections: list[str] = list(prop_errors)
            if not diff.strip():
                objections.append("candidate produced an empty diff against parent")

            if proposal is not None:
                edits = proposal["edits"]
                if len(edits) > budget:
                    objections.append(
                        f"candidate declared {len(edits)} independent edits, exceeding this round's annealed edit budget b_t={budget}"
                    )
                if explore["reserved_slot"]:
                    untried_set = set(explore["untried"])
                    touched = {str(e.get("component")) for e in edits}
                    if not (touched & untried_set):
                        objections.append(
                            f"reserved exploration slot requires at least one diff-evidenced edit on an untried component in {sorted(untried_set)}, got {sorted(touched)}"
                        )

            hard_hits = precheck(diff, public_task_ids=train_task_ids) if diff.strip() else []
            for hit in hard_hits:
                objections.append(f"precheck: {hit}")

            critic_verdict: dict[str, Any] = {
                "verdict": "reject" if objections else "accept",
                "reasons": list(objections),
                "risk_notes": [],
            }

            if not objections and proposal is not None and use_llm_critic:
                critic_cfg = dict(ctx.config)
                if ctx.config.get("critic_model"):
                    critic_cfg["model"] = ctx.config["critic_model"]
                if isinstance(critic_cfg.get("agent_kwargs"), dict):
                    kw = dict(critic_cfg["agent_kwargs"])
                    if kw.get("reasoning_effort") == "xhigh":
                        kw["reasoning_effort"] = "high"
                    critic_cfg["agent_kwargs"] = kw
                critic_ctx = replace(ctx, config=critic_cfg, timeout_s=critic_timeout_s)
                critic_prompt = build_critic_prompt(
                    diff=diff,
                    summary=str(proposal.get("summary") or ""),
                    edits=proposal["edits"],
                    budget=budget,
                    reserved_slot=bool(explore["reserved_slot"]),
                    untried=explore["untried"],
                )
                try:
                    with review_checkout(checkout, critic_ctx) as reviewer:
                        c_res = run_readonly_agent(
                            reviewer,
                            critic_prompt,
                            replace(critic_ctx, checkout=reviewer),
                            output_dir=mutate_dir / "critic_runs" / f"attempt-{attempt}",
                            job_name=f"rrsi-critic-gen-{re.sub(r'[^A-Za-z0-9_.-]+', '-', str(ctx.genid))}-a{attempt}",
                            timeout_s=critic_timeout_s,
                            response_file=CRITIC_RESPONSE_FILE,
                        )
                    total_usage = _merge_usage(total_usage, _safe_usage(c_res.usage))
                    critic_verdict = parse_critic_verdict(c_res.output)
                except (AgentCommandError, RuntimeError, ValueError) as exc:
                    critic_verdict = {
                        "verdict": "reject",
                        "reasons": [f"llm_critic_unavailable: {exc}"],
                        "risk_notes": [],
                    }

            repair_log.append(
                {
                    "attempt": attempt,
                    "verdict": critic_verdict.get("verdict"),
                    "reasons": critic_verdict.get("reasons", []),
                    "risk_notes": critic_verdict.get("risk_notes", []),
                    "n_edits": len(proposal["edits"]) if proposal else 0,
                    "components": [e["component"] for e in proposal["edits"]] if proposal else [],
                }
            )

            if critic_verdict.get("verdict") == "accept" and proposal is not None:
                final_proposal = proposal
                final_critic = critic_verdict
                break

            final_proposal = proposal
            final_critic = critic_verdict
            repair_brief = {
                "attempt": attempt + 1,
                "max_repair_rounds": repair_rounds,
                "verdict": "reject",
                "objections": critic_verdict.get("reasons") or ["critic rejected candidate"],
                "risk_notes": critic_verdict.get("risk_notes") or [],
            }

        write_json_atomic(mutate_dir / "repair_history.json", repair_log)
        write_json_atomic(mutate_dir / "critic.json", final_critic)
        if final_proposal is not None:
            write_json_atomic(mutate_dir / "proposal.json", final_proposal)

        # Ensure control file is never left behind
        (checkout / PROPOSAL_FILE).unlink(missing_ok=True)

        patch = create_candidate_patch(
            checkout=checkout,
            parent_ref=parent_ref,
            surface=surface,
            repair=False,
        )
        (mutate_dir / "patch.diff").write_text(patch.diff, encoding="utf-8")
        (mutate_dir / "candidate.patch").write_text(patch.diff, encoding="utf-8")
        write_json_atomic(mutate_dir / "changed.json", patch.changed_paths)
        write_json_atomic(mutate_dir / "surface-check.json", patch.surface_report)
        components = [e["component"] for e in final_proposal["edits"]] if final_proposal else []
        notes = [
            f"runner={runner}",
            f"b_t={budget}",
            f"components={','.join(components) or 'none'}",
            f"critic={final_critic.get('verdict')}",
            f"repairs={max(0, len(repair_log) - 1)}",
        ]
        return MutateResult(changed=patch.changed_paths, notes=notes, usage=total_usage)


if __name__ == "__main__":
    sdk.main(RrsiMutate, config_schema=CONFIG)
