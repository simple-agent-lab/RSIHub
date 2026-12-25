"""RRSI selection-side regularization Gate (Algorithm 2: noise-adjusted floor + token/novelty cost rule)."""

from __future__ import annotations

import subprocess
from pathlib import Path

from evolve.archive import archive_path, merged_rows
from evolve.frozen import sdk
from evolve.frozen.config import Config, number, string
from evolve.frozen.interfaces import GateOperator, GateResult, OperatorContext, Row
from library._methods_shared.rrsi import (
    CandidateMeasurement,
    History,
    SelectionParams,
    classify_diff,
    ensure_frontier_initialized,
    extract_eval_cost,
    judge,
    parse_genid_round,
    read_json_safe,
    resolve_noise_band_delta,
    rrsi_state_dir,
    snapshot_before_round,
    write_json_atomic,
)

CONFIG = Config(
    {
        "delta": number(
            minimum=0.0,
            description="Empirical noise band delta (omit to auto-calibrate delta = delta_z * sd_null from gen/0).",
        ),
        "delta_z": number(
            default=2.0,
            minimum=0.1,
            description="Standard-deviation multiplier z when calibrating delta from gen/0.",
        ),
        "beta0": number(
            default=0.10,
            description="Free relative token-cost allowance for candidates gaining more than delta (Eq. tokenbudget).",
        ),
        "beta1": number(
            minimum=0.0,
            description="Cost slope per unit gain. Defaults to 0.25 times the Gate trial count.",
        ),
        "w_s": number(
            default=0.0,
            description="Within-band shaped weight on score gain Delta S (Algorithm 2 line 5).",
        ),
        "w_c": number(
            default=15.0,
            minimum=0.0,
            description="Within-band shaped penalty weight on relative cost increase Delta C.",
        ),
        "w_n": number(
            default=0.5,
            minimum=0.0,
            description="Within-band shaped bonus weight on structural novelty nu(l') over K_str.",
        ),
        "cost_metric": string(
            default="auto",
            choices=("auto", "tokens", "usd"),
            description="Empirical cost metric C ('auto' uses mean policy tokens from Harbor replay envelopes).",
        ),
        "min_scoreable_fraction": number(
            default=0.80,
            minimum=0.0,
            maximum=1.0,
            description="Non-compensatory domain guard: minimum fraction of expected trials that must be scoreable.",
        ),
    }
)


def _candidate_components(workspace: Path, run_dir: Path, child: Row) -> list[str]:
    proposal = read_json_safe(run_dir / "mutate" / "proposal.json")
    if isinstance(proposal, dict) and isinstance(proposal.get("edits"), list):
        comps = [str(e.get("component")) for e in proposal["edits"] if isinstance(e, dict) and e.get("component")]
        if comps:
            return comps
    patch_file = run_dir / "mutate" / "candidate.patch"
    if patch_file.is_file():
        return [classify_diff(patch_file.read_text(encoding="utf-8", errors="replace"))]
    parent = child.get("parent")
    tag = child.get("tag")
    if parent is not None and tag:
        diff = subprocess.run(
            ["git", "-C", str(workspace), "diff", f"gen/{parent}", str(tag), "--", "target"],
            capture_output=True,
            text=True,
            check=False,
        ).stdout
        if diff.strip():
            return [classify_diff(diff)]
    return ["prompt"]


def _domain_guards(child: Row, min_scoreable_fraction: float) -> list[str]:
    guards: list[str] = []
    expected = child.get("expected_trials")
    scoreable = child.get("scoreable_trials")
    if (
        isinstance(expected, int)
        and not isinstance(expected, bool)
        and expected > 0
        and isinstance(scoreable, int)
        and not isinstance(scoreable, bool)
    ):
        frac = scoreable / expected
        if frac + 1e-12 < min_scoreable_fraction:
            guards.append(
                f"scoreable trial fraction {frac:.3f} ({scoreable}/{expected}) < min_scoreable_fraction {min_scoreable_fraction:.3f}"
            )
    return guards


class RrsiGate(GateOperator):
    """Apply RRSI Algorithm 2 admissibility check (noise-adjusted floor, token/novelty cost rule, guards)."""

    def decide(self, child: Row, parent: Row | None, ctx: OperatorContext) -> GateResult:
        task_hash = child.get("task_set_hash")
        if parent is None or parent.get("score") is None:
            return GateResult(decision="reject", reason=f"parent has no score for same task hash {task_hash}")
        if (
            parent.get("task_set_hash") is not None
            and task_hash is not None
            and parent.get("task_set_hash") != task_hash
        ):
            return GateResult(
                decision="reject",
                reason=f"mismatched task_set_hash {task_hash} vs parent {parent.get('task_set_hash')}",
            )
        if child.get("score") is None:
            return GateResult(decision="reject", reason="candidate has no score")

        cost_metric = str(ctx.config.get("cost_metric") or "auto")
        rows = merged_rows(archive_path(ctx.workspace)) if archive_path(ctx.workspace).is_file() else [parent, child]
        frontier = ensure_frontier_initialized(ctx.workspace, rows, cost_metric=cost_metric)

        delta_cfg = ctx.config.get("delta")
        delta, cal_meta = resolve_noise_band_delta(
            ctx.workspace,
            rows,
            configured_delta=(
                float(delta_cfg) if isinstance(delta_cfg, (int, float)) and not isinstance(delta_cfg, bool) else None
            ),
            delta_z=float(ctx.config.get("delta_z", 2.0)),
        )

        round_t, _, variant_label = parse_genid_round(str(child.get("genid") or ctx.genid))
        if round_t < 0:
            round_t = 0

        inc_before, s_star_before, _ = snapshot_before_round(frontier, round_t)
        parent_score = float(parent["score"])
        parent_cost, parent_cost_source = extract_eval_cost(ctx.workspace, parent, cost_metric=cost_metric)

        # Use matched parent's (S_t, C_t) directly for Delta S and Delta C, and max(S*_frontier, parent_score) for floor S*.
        incumbent_S = parent_score
        incumbent_C = parent_cost
        if incumbent_C is None and str(inc_before.get("genid")) == str(parent.get("genid")) and inc_before.get("C"):
            incumbent_C = float(inc_before["C"])
            parent_cost_source = "matched_frontier"
        s_star = max(float(s_star_before), parent_score)

        cand_score = float(child["score"])
        cand_cost, cand_cost_source = extract_eval_cost(ctx.workspace, child, cost_metric=cost_metric)

        state_dir = rrsi_state_dir(ctx.workspace)
        history = History(state_dir / "history.jsonl")
        incumbent_counts = history.incumbent_component_counts(before_round=round_t)
        components = _candidate_components(ctx.workspace, ctx.run_dir, child)
        guards = _domain_guards(child, float(ctx.config.get("min_scoreable_fraction", 0.80)))

        # Each additional successful trial buys 25 percentage points of cost growth.
        n_trials = child.get("expected_trials") or parent.get("expected_trials") or 178
        params = SelectionParams(
            delta=delta,
            beta0=float(ctx.config.get("beta0", 0.10)),
            beta1=float(ctx.config.get("beta1", 0.25 * n_trials)),
            w_s=float(ctx.config.get("w_s", 0.0)),
            w_c=float(ctx.config.get("w_c", 15.0)),
            w_n=float(ctx.config.get("w_n", 0.5)),
        )
        measurement = CandidateMeasurement(
            genid=str(child.get("genid") or ctx.genid),
            variant=variant_label,
            components=components,
            S=cand_score,
            C=cand_cost,
            guards=guards,
        )
        decision = judge(
            measurement,
            incumbent_S=incumbent_S,
            incumbent_C=incumbent_C,
            S_star=s_star,
            params=params,
            incumbent_counts=incumbent_counts,
        )

        gate_artifact = {
            "round": round_t,
            "genid": measurement.genid,
            "variant": variant_label,
            "components": components,
            "incumbent_S": incumbent_S,
            "incumbent_C": incumbent_C,
            "incumbent_cost_source": parent_cost_source,
            "candidate_C": cand_cost,
            "candidate_cost_source": cand_cost_source,
            "S_star": s_star,
            "calibration": cal_meta,
            "beta1": params.beta1,
            "incumbent_component_counts": incumbent_counts,
            "decision": decision.to_dict(),
        }
        write_json_atomic(ctx.run_dir / "gate" / "rrsi_decision.json", gate_artifact)

        return GateResult(
            decision="accept" if decision.admissible else "reject",
            reason=decision.reason,
        )


if __name__ == "__main__":
    sdk.main(RrsiGate, config_schema=CONFIG)
