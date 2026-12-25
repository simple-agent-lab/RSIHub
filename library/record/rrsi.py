"""Persist RRSI per-edit history L_t, counterfactual attribution scoreboard, and round-winner frontier updates."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from evolve.archive import archive_path, merged_rows
from evolve.frozen import sdk
from evolve.frozen.config import Config, string
from evolve.frozen.interfaces import OperatorContext, RecordOperator, RecordResult
from library._methods_shared.rrsi import (
    History,
    advance_frontier_for_round,
    ensure_frontier_initialized,
    extract_eval_cost,
    parse_genid_round,
    per_task_rewards_from_row,
    read_json_safe,
    relative_cost_change,
    rrsi_state_dir,
    snapshot_before_round,
    write_json_atomic,
)

CONFIG = Config(
    {
        "cost_metric": string(
            default="auto",
            choices=("auto", "tokens", "usd"),
            description="Empirical cost metric persisted into RRSI history and frontier state.",
        ),
    }
)


def _relative_if_exists(path: Path, workspace: Path) -> str | None:
    if not path.is_file():
        return None
    try:
        return path.relative_to(workspace).as_posix()
    except ValueError:
        return str(path)


def _anonymized_gate_attribution(parent_row: dict[str, Any] | None, child_row: dict[str, Any]) -> dict[str, int]:
    """Compute anonymized task-level gain/regression counts on Gate WITHOUT exposing Gate task names."""
    if not parent_row:
        return {"gate_tasks_improved": 0, "gate_tasks_regressed": 0}
    p_tasks = per_task_rewards_from_row(parent_row)
    c_tasks = per_task_rewards_from_row(child_row)
    improved = 0
    regressed = 0
    for tid, p_rews in p_tasks.items():
        c_rews = c_tasks.get(tid)
        if not p_rews or not c_rews:
            continue
        p_mean = sum(p_rews) / len(p_rews)
        c_mean = sum(c_rews) / len(c_rews)
        if c_mean > p_mean + 1e-9:
            improved += 1
        elif c_mean < p_mean - 1e-9:
            regressed += 1
    return {"gate_tasks_improved": improved, "gate_tasks_regressed": regressed}


def _prediction_outcome(edit: dict[str, Any], comparison: dict[str, Any]) -> dict[str, Any]:
    predicted = set(edit.get("predicted_affected") or [])
    measured = predicted.intersection(comparison.get("paired", {}))
    hits = sorted(measured.intersection(comparison.get("improved", [])))
    return {
        "n_predicted_train_tasks": len(predicted),
        "predicted_train_tasks": sorted(predicted),
        "n_predicted": len(measured),
        "unmeasured": sorted(predicted - measured),
        "predicted_hit": hits,
        "hit_rate": round(len(hits) / len(measured), 2) if measured else None,
        "unpredicted_regressions": sorted(set(comparison.get("regressed", [])) - predicted),
    }


def _replace_predictions(path: Path, genid: str, entries: list[dict[str, Any]]) -> None:
    lines = path.read_text().splitlines() if path.is_file() else []
    retained = [line for line in lines if line and json.loads(line).get("genid") != genid]
    retained.extend(json.dumps(entry, ensure_ascii=False, sort_keys=True) for entry in entries)
    temp = path.with_suffix(".jsonl.tmp")
    temp.write_text("".join(line + "\n" for line in retained), encoding="utf-8")
    temp.replace(path)


class RrsiRecord(RecordOperator):
    """Record per-edit RRSI history ``L_t``, reconcile multi-variant round winner, and annotate archive."""

    def annotate(self, child: dict[str, Any], ctx: OperatorContext) -> RecordResult:
        cost_metric = str(ctx.config.get("cost_metric") or "auto")
        genid = str(child.get("genid") or ctx.genid)
        parent_id = str(child.get("parent") or ctx.parent or "0")
        round_t, _, variant_label = parse_genid_round(genid)
        if round_t < 0:
            round_t = 0

        rows = merged_rows(archive_path(ctx.workspace)) if archive_path(ctx.workspace).is_file() else [child]
        frontier = ensure_frontier_initialized(ctx.workspace, rows, cost_metric=cost_metric)
        state_dir = rrsi_state_dir(ctx.workspace)
        history = History(state_dir / "history.jsonl")

        proposal = read_json_safe(ctx.run_dir / "mutate" / "proposal.json")
        proposal = proposal if isinstance(proposal, dict) else {}
        edits = [e for e in (proposal.get("edits") or []) if isinstance(e, dict)]
        directives = read_json_safe(ctx.run_dir / "mutate" / "directives.json")
        directives = directives if isinstance(directives, dict) else {}
        gate_artifact = read_json_safe(ctx.run_dir / "gate" / "rrsi_decision.json")
        gate_artifact = gate_artifact if isinstance(gate_artifact, dict) else {}
        decision = gate_artifact.get("decision") if isinstance(gate_artifact.get("decision"), dict) else {}

        diff_rel = _relative_if_exists(
            ctx.run_dir / "mutate" / "candidate.patch", ctx.workspace
        ) or _relative_if_exists(ctx.run_dir / "mutate" / "diff.patch", ctx.workspace)

        status = str(child.get("status") or "")
        score_raw = child.get("score")
        has_score = isinstance(score_raw, (int, float)) and not isinstance(score_raw, bool) and status == "complete"

        parent_row = next(
            (r for r in reversed(rows) if str(r.get("genid")) == parent_id and r.get("score") is not None), None
        )
        inc_before, _, _ = snapshot_before_round(frontier, round_t)

        if not has_score:
            # Dropped before Gate measurement (no_proposal, rejected_validation / critic_reject, infra failure, etc.)
            # Recorded with delta_S = None so it never pollutes T_t or g_t (upstream history.py line 39).
            outcome_label = status or "not_evaluated"
            detail = str(child.get("reason") or child.get("note") or outcome_label)
            history.upsert_candidate(
                t=round_t,
                genid=genid,
                variant=variant_label,
                parent=parent_id,
                edits=edits,
                outcome=outcome_label,
                delta_S=None,
                delta_C=None,
                accepted=False,
                S=None,
                C=None,
                diff_path=diff_rel,
                detail=detail,
            )
            delta_s_val = None
            delta_c_val = None
            cand_cost = None
            admissible = False
        else:
            cand_score = float(score_raw)
            cand_cost, _ = extract_eval_cost(ctx.workspace, child, cost_metric=cost_metric)
            if isinstance(decision.get("delta_S"), (int, float)):
                delta_s_val = float(decision["delta_S"])
            else:
                base_s = (
                    float(parent_row["score"])
                    if parent_row and parent_row.get("score") is not None
                    else float(inc_before.get("S") or 0.0)
                )
                delta_s_val = cand_score - base_s

            if cand_cost is None:
                delta_c_val = None
            elif isinstance(decision.get("delta_C"), (int, float)):
                delta_c_val = float(decision["delta_C"])
            else:
                p_cost, _ = (
                    extract_eval_cost(ctx.workspace, parent_row, cost_metric=cost_metric)
                    if parent_row
                    else (None, "none")
                )
                delta_c_val = relative_cost_change(cand_cost, p_cost) if p_cost else None

            admissible = bool(child.get("valid_parent") is True or decision.get("admissible") is True)
            provisional_outcome = "ACCEPTED" if admissible else "REJECTED"
            detail = str(decision.get("reason") or child.get("reason") or "")
            history.upsert_candidate(
                t=round_t,
                genid=genid,
                variant=variant_label,
                parent=parent_id,
                edits=edits,
                outcome=provisional_outcome,
                delta_S=delta_s_val,
                delta_C=delta_c_val,
                accepted=admissible,
                S=cand_score,
                C=cand_cost,
                diff_path=diff_rel,
                detail=detail,
            )

            comparison = read_json_safe(ctx.run_dir / "validate" / "train-comparison.json") or {}
            anon_gate = _anonymized_gate_attribution(parent_row, child)
            entries = [
                {
                    "t": round_t,
                    "genid": genid,
                    "variant": variant_label,
                    "edit_id": edit["id"],
                    "component": edit.get("component"),
                    "hypothesis": str(edit.get("hypothesis") or "")[:160],
                    "delta_S": round(delta_s_val, 6),
                    **_prediction_outcome(edit, comparison),
                    **anon_gate,
                }
                for edit in edits
            ]
            _replace_predictions(state_dir / "attribution.jsonl", genid, entries)

        # Reconcile round t across all recorded siblings so far (supports m >= 1 seamlessly).
        round_admissible: list[tuple[float, int, str, float | None, str]] = []
        for row in rows:
            if row.get("purpose") == "anchor" or row.get("kind") == "anchor":
                continue
            r_genid = str(row.get("genid") or "")
            if not r_genid or r_genid == "0":
                continue
            r_t, r_v_idx, r_var = parse_genid_round(r_genid)
            if r_t != round_t:
                continue
            # Use latest child payload for the currently-recording genid
            eff = child if r_genid == genid else row
            if (
                eff.get("valid_parent") is True
                and isinstance(eff.get("score"), (int, float))
                and not isinstance(eff.get("score"), bool)
            ):
                s_val = float(eff["score"])
                c_val, _ = extract_eval_cost(ctx.workspace, eff, cost_metric=cost_metric)
                round_admissible.append((s_val, -r_v_idx, r_genid, c_val, r_var))

        if has_score and admissible and not any(item[2] == genid for item in round_admissible):
            _, cur_v_idx, _ = parse_genid_round(genid)
            round_admissible.append((float(score_raw), -cur_v_idx, genid, cand_cost, variant_label))

        if round_admissible:
            best = max(round_admissible, key=lambda item: (item[0], item[1]))
            winner_genid = best[2]
            history.reconcile_round_winner(round_t, winner_genid)
            updated_frontier = advance_frontier_for_round(
                ctx.workspace,
                t=round_t,
                winner_genid=winner_genid,
                winner_S=best[0],
                winner_C=best[3],
                winner_variant=best[4],
                rows=rows,
                cost_metric=cost_metric,
            )
            final_outcome = "ACCEPTED" if winner_genid == genid else ("LOST" if admissible else "REJECTED")
        else:
            history.reconcile_round_winner(round_t, None)
            updated_frontier = advance_frontier_for_round(
                ctx.workspace,
                t=round_t,
                winner_genid=None,
                winner_S=None,
                winner_C=None,
                rows=rows,
                cost_metric=cost_metric,
            )
            final_outcome = "REJECTED" if has_score else (status or "not_evaluated")

        components = [str(e.get("component")) for e in edits if e.get("component")]
        experience = {
            "round": round_t,
            "genid": genid,
            "variant": variant_label,
            "parent": parent_id,
            "status": status,
            "outcome": final_outcome,
            "admissible": admissible,
            "score": float(score_raw) if has_score else None,
            "C": cand_cost,
            "delta_S": delta_s_val,
            "delta_C": delta_c_val,
            "novelty": decision.get("novelty", 0),
            "b_t": directives.get("b_t"),
            "sigma_t": directives.get("sigma_t"),
            "reserved_slot": (directives.get("explore") or {}).get("reserved_slot", False),
            "components": components,
            "edits": edits,
            "S_star": updated_frontier.get("S_star"),
            "incumbent_after": (updated_frontier.get("incumbent") or {}).get("genid"),
        }
        exp_path = ctx.run_dir / "record" / "rrsi-experience.json"
        write_json_atomic(exp_path, experience)
        exp_rel = exp_path.relative_to(ctx.workspace).as_posix()

        rrsi_fields: dict[str, Any] = {
            "round": round_t,
            "variant": variant_label,
            "outcome": final_outcome,
            "admissible": admissible,
            "components": components,
            "n_edits": len(edits),
            "b_t": directives.get("b_t"),
            "sigma_t": directives.get("sigma_t"),
            "novelty": decision.get("novelty", 0),
            "C": cand_cost,
            "delta_S": delta_s_val,
            "delta_C": delta_c_val,
            "S_star": updated_frontier.get("S_star"),
            "experience_record": exp_rel,
        }
        return RecordResult(fields={"rrsi": rrsi_fields, "experience_record": exp_rel})


if __name__ == "__main__":
    sdk.main(RrsiRecord, config_schema=CONFIG)
