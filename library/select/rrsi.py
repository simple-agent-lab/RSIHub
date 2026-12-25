"""Select the RRSI incumbent parent and reconcile prior-round argmax frontier state."""

from __future__ import annotations

from typing import Any

from evolve.frozen import sdk
from evolve.frozen.config import string
from evolve.frozen.interfaces import ArchiveView, OperatorContext, SelectOperator, SelectResult
from library._methods_shared.rrsi import (
    History,
    advance_frontier_for_round,
    ensure_frontier_initialized,
    extract_eval_cost,
    parse_genid_round,
    rrsi_state_dir,
)
from library.select._config import SELECT_CONFIG

CONFIG = SELECT_CONFIG.extend(
    {
        "cost_metric": string(
            default="auto",
            choices=("auto", "tokens", "usd"),
            description="Empirical cost metric used when seeding or reconciling frontier state.",
        ),
    }
)


def _gen_sort_key(row: dict[str, Any]) -> tuple[int, float, str]:
    genid = str(row.get("genid") or "")
    t, v_idx, _ = parse_genid_round(genid)
    score = (
        float(row["score"])
        if isinstance(row.get("score"), (int, float)) and not isinstance(row.get("score"), bool)
        else -1.0
    )
    return (t, score, f"{9999 - v_idx:04d}:{genid}")


def _reconcile_completed_rounds(
    workspace,
    rows: list[dict[str, Any]],
    valid_by_genid: dict[str, dict[str, Any]],
    *,
    current_round_t: int,
    cost_metric: str,
) -> dict[str, Any]:
    """Ensure every completed round ``r < current_round_t`` has a finalized frontier entry and reconciled history."""
    frontier = ensure_frontier_initialized(workspace, rows, cost_metric=cost_metric)
    state_dir = rrsi_state_dir(workspace)
    history = History(state_dir / "history.jsonl")

    by_round: dict[int, list[dict[str, Any]]] = {}
    for row in rows:
        if row.get("purpose") == "anchor" or row.get("kind") == "anchor":
            continue
        genid = str(row.get("genid") or "")
        if not genid or genid == "0":
            continue
        r_t, _, _ = parse_genid_round(genid)
        if 0 <= r_t < current_round_t:
            by_round.setdefault(r_t, []).append(row)

    existing_steps = {
        int(entry.get("t", -1)) for entry in (frontier.get("trajectory") or []) if isinstance(entry, dict)
    }

    for r_t in range(0, max(0, current_round_t)):
        round_rows = by_round.get(r_t, [])
        admissible_rows = [
            row
            for row in round_rows
            if str(row.get("genid") or "") in valid_by_genid
            and isinstance(row.get("score"), (int, float))
            and not isinstance(row.get("score"), bool)
        ]
        if admissible_rows:
            # Algorithm 2 line 7: H_{t+1} = argmax_{H' admissible} S'
            def _winner_key(row: dict[str, Any]) -> tuple[float, int]:
                s = float(row["score"])
                _, v_idx, _ = parse_genid_round(str(row.get("genid") or ""))
                return (s, -v_idx)

            winner = max(admissible_rows, key=_winner_key)
            w_genid = str(winner["genid"])
            w_score = float(winner["score"])
            w_cost, _ = extract_eval_cost(workspace, winner, cost_metric=cost_metric)
            _, _, w_var = parse_genid_round(w_genid)
            history.reconcile_round_winner(r_t, w_genid)
            frontier = advance_frontier_for_round(
                workspace,
                t=r_t,
                winner_genid=w_genid,
                winner_S=w_score,
                winner_C=w_cost,
                winner_variant=w_var,
                rows=rows,
                cost_metric=cost_metric,
            )
        elif (r_t + 1) not in existing_steps:
            history.reconcile_round_winner(r_t, None)
            frontier = advance_frontier_for_round(
                workspace,
                t=r_t,
                winner_genid=None,
                winner_S=None,
                winner_C=None,
                rows=rows,
                cost_metric=cost_metric,
            )

    return frontier


class RrsiSelect(SelectOperator):
    """Return the active RRSI incumbent ``H_t`` (broadcast by driver across ``m`` variants)."""

    def pick(self, archive: ArchiveView, ctx: OperatorContext) -> SelectResult:
        valid_parents = archive.valid_parents()
        if not valid_parents:
            raise SystemExit("no valid RRSI parents in archive")
        valid_by_genid = {str(row.get("genid")): row for row in valid_parents}
        rows = archive.rows()
        cost_metric = str(ctx.config.get("cost_metric") or "auto")
        current_t, _, _ = parse_genid_round(ctx.genid)
        if current_t < 0:
            current_t = 0

        frontier = _reconcile_completed_rounds(
            ctx.workspace,
            rows,
            valid_by_genid,
            current_round_t=current_t,
            cost_metric=cost_metric,
        )
        incumbent_id = str((frontier.get("incumbent") or {}).get("genid") or "")
        if incumbent_id in valid_by_genid:
            chosen = incumbent_id
        elif "0" in valid_by_genid and not any(k != "0" for k in valid_by_genid):
            chosen = "0"
        else:
            chosen = str(max(valid_parents, key=_gen_sort_key)["genid"])
        return SelectResult(parents=[chosen])


if __name__ == "__main__":
    sdk.main(RrsiSelect, config_schema=CONFIG)
