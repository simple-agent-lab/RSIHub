"""Edit history L_t, frontier state, stall/exploration directives, and prune set B_t.

Implements ``rrsi/history.py`` and ``rrsi/loop.py`` durable state management
inside an RSIHub workspace under ``<workspace>/runs/rrsi/``:
- ``history.jsonl``: one JSONL record per edit (Eq. history)
- ``frontier.json``: incumbent ``H_t``, running max ``S*``, and per-round trajectory
- ``attribution.jsonl``: per-edit counterfactual prediction hit rates (Train-only IDs)
- ``global_analysis.json``: stable failure-mode and success-habit labels across rounds
"""

from __future__ import annotations

import json
import math
import time
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from .calibrate import calibrate_delta, extract_eval_cost
from .components import K

MEASURED_OUTCOMES = frozenset({"ACCEPTED", "REJECTED", "LOST"})


def rrsi_state_dir(workspace: Path) -> Path:
    path = workspace / "runs" / "rrsi"
    path.mkdir(parents=True, exist_ok=True)
    return path


def write_json_atomic(path: Path, payload: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, indent=2, ensure_ascii=False, sort_keys=True) + "\n", encoding="utf-8")
    tmp.replace(path)


def read_json_safe(path: Path) -> Any:
    if not path.is_file():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None


class History:
    """Per-edit JSONL history ``L_t`` and summary queries ``T_t``, ``g_t``, ``B_t``."""

    def __init__(self, path: Path | str) -> None:
        self.path = Path(path)

    def records(self) -> list[dict[str, Any]]:
        if not self.path.is_file():
            return []
        rows: list[dict[str, Any]] = []
        for line in self.path.read_text(encoding="utf-8").splitlines():
            stripped = line.strip()
            if not stripped:
                continue
            try:
                item = json.loads(stripped)
            except json.JSONDecodeError:
                continue
            if isinstance(item, dict):
                rows.append(item)
        return rows

    def _write_all(self, rows: Sequence[Mapping[str, Any]]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".jsonl.tmp")
        tmp.write_text(
            "".join(json.dumps(dict(row), ensure_ascii=False, sort_keys=True) + "\n" for row in rows),
            encoding="utf-8",
        )
        tmp.replace(self.path)

    def append(self, rec: Mapping[str, Any]) -> None:
        row = dict(rec)
        row.setdefault("ts", time.strftime("%Y-%m-%d %H:%M:%S"))
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n")

    def has_genid(self, genid: str) -> bool:
        target = str(genid)
        return any(str(row.get("genid")) == target for row in self.records())

    def upsert_candidate(
        self,
        *,
        t: int,
        genid: str,
        variant: str,
        parent: str | None,
        edits: Sequence[Mapping[str, Any]],
        outcome: str,
        delta_S: float | None,
        delta_C: float | None,
        accepted: bool,
        S: float | None,
        C: float | None,
        diff_path: str | None,
        detail: str = "",
    ) -> None:
        """Write or replace the per-edit records for candidate ``genid``."""
        existing = [row for row in self.records() if str(row.get("genid")) != str(genid)]
        normalized_edits = list(edits) if edits else [{"id": "C1", "component": None, "hypothesis": None}]
        ts = time.strftime("%Y-%m-%d %H:%M:%S")
        for idx, edit in enumerate(normalized_edits, start=1):
            existing.append(
                {
                    "ts": ts,
                    "t": int(t),
                    "genid": str(genid),
                    "variant": str(variant),
                    "parent": str(parent) if parent is not None else None,
                    "edit_id": str(edit.get("id") or f"C{idx}"),
                    "component": edit.get("component"),
                    "hypothesis": edit.get("hypothesis") or edit.get("mechanism"),
                    "targets_mode": edit.get("targets_mode"),
                    "predicted_affected": list(edit.get("predicted_affected") or []),
                    "diff": diff_path,
                    "delta_S": None if delta_S is None else round(float(delta_S), 6),
                    "delta_C": None if delta_C is None else round(float(delta_C), 6),
                    "accepted": bool(accepted),
                    "outcome": str(outcome),
                    "S": None if S is None else round(float(S), 6),
                    "C": None if C is None else round(float(C), 1),
                    "bundle": len(normalized_edits),
                    "detail": str(detail)[:600] if detail else "",
                }
            )
        self._write_all(existing)

    def reconcile_round_winner(self, t: int, winner_genid: str | None) -> None:
        """Ensure at most one admissible candidate in round ``t`` is marked ``ACCEPTED``; others become ``LOST``."""
        rows = self.records()
        changed = False
        for row in rows:
            if row.get("t") != int(t) or row.get("edit_id") is None:
                continue
            outcome = str(row.get("outcome") or "")
            if outcome not in {"ACCEPTED", "LOST"}:
                continue
            is_winner = winner_genid is not None and str(row.get("genid")) == str(winner_genid)
            desired_outcome = "ACCEPTED" if is_winner else "LOST"
            if row.get("accepted") != is_winner or outcome != desired_outcome:
                row["accepted"] = is_winner
                row["outcome"] = desired_outcome
                changed = True
        if changed:
            self._write_all(rows)

    def measured(self, *, before_round: int | None = None) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for row in self.records():
            if row.get("delta_S") is None or row.get("component") not in K:
                continue
            if before_round is not None and int(row.get("t", 10**9)) >= int(before_round):
                continue
            out.append(row)
        return out

    def tried(self, *, before_round: int | None = None) -> set[str]:
        """``T_t``: components with at least one measured edit."""
        return {str(row["component"]) for row in self.measured(before_round=before_round)}

    def accepted_edits(self, *, before_round: int | None = None) -> dict[str, list[dict[str, Any]]]:
        """Accepted machinery currently in the incumbent, grouped by component."""
        out: dict[str, list[dict[str, Any]]] = {comp: [] for comp in K}
        for row in self.records():
            if not row.get("accepted") or row.get("component") not in out:
                continue
            if before_round is not None and int(row.get("t", 10**9)) >= int(before_round):
                continue
            comp = str(row["component"])
            out[comp].append(
                {
                    "t": row.get("t"),
                    "genid": row.get("genid"),
                    "edit_id": row.get("edit_id"),
                    "hypothesis": row.get("hypothesis"),
                    "delta_S": row.get("delta_S"),
                }
            )
        return out

    def incumbent_component_counts(self, *, before_round: int | None = None) -> dict[str, int]:
        return {comp: len(items) for comp, items in self.accepted_edits(before_round=before_round).items()}

    def yield_g(self, t: int, n_prune: int) -> dict[str, float]:
        """``g_t(l)`` for every tried component before round ``t``; ``-inf`` when nothing in window."""
        tried = self.tried(before_round=t)
        g: dict[str, float] = {comp: -math.inf for comp in tried}
        for row in self.measured(before_round=t):
            if int(t) - int(row["t"]) <= int(n_prune):
                comp = str(row["component"])
                g[comp] = max(g.get(comp, -math.inf), float(row["delta_S"]))
        return g

    def prune_set(self, t: int, n_prune: int) -> list[dict[str, Any]]:
        """``B_t = {l in T_t : g_t(l) <= 0}`` with accepted incumbent edits eligible for removal."""
        g = self.yield_g(t, n_prune)
        accepted = self.accepted_edits(before_round=t)
        out: list[dict[str, Any]] = []
        for comp in sorted(g):
            if g[comp] <= 0.0:
                out.append(
                    {
                        "component": comp,
                        "recent_best_gain": None if g[comp] == -math.inf else round(g[comp], 5),
                        "accepted_edits_in_incumbent": accepted.get(comp, []),
                    }
                )
        return out

    def render(self, n: int = 40, *, before_round: int | None = None) -> list[dict[str, Any]]:
        """Compact view of recent history records for proposer prompts (caps unmeasured aborts at 4)."""
        recs = [
            row
            for row in self.records()
            if row.get("edit_id") is not None and (before_round is None or int(row.get("t", 10**9)) < int(before_round))
        ]
        kept: list[dict[str, Any]] = []
        unmeasured = 0
        for row in reversed(recs):
            if row.get("delta_S") is None:
                unmeasured += 1
                if unmeasured > 4:
                    continue
            kept.append(row)
            if len(kept) >= n:
                break
        keys = (
            "t",
            "genid",
            "variant",
            "edit_id",
            "component",
            "hypothesis",
            "targets_mode",
            "delta_S",
            "delta_C",
            "accepted",
            "outcome",
            "bundle",
            "detail",
        )
        return [{k: row.get(k) for k in keys if row.get(k) is not None} for row in reversed(kept)]


def stall_flag(trajectory_scores: Sequence[float], t: int, w: int, delta: float) -> int:
    """``sigma_t = 1[S_t - S_{t-w} <= delta]``; ``0`` while fewer than ``w`` rounds exist."""
    if w <= 0 or t < w or t >= len(trajectory_scores) or t - w < 0:
        return 0
    return int(float(trajectory_scores[t]) - float(trajectory_scores[t - w]) <= float(delta) + 1e-12)


def exploration(
    t: int,
    stall: int,
    tried: set[str],
    m_draft: int,
    *,
    variant_index: int = 0,
    fan_out: int = 1,
) -> dict[str, Any]:
    """Build ``E_t = (sigma_t, U_t, m_draft, reserved_slot)`` and proposer directive text."""
    untried = [comp for comp in K if comp not in tried]
    effective_fan_out = max(1, int(fan_out))
    draft_slots = max(0, int(m_draft))
    reserved = bool(stall and untried and draft_slots > 0 and variant_index >= max(0, effective_fan_out - draft_slots))
    if stall and untried:
        text = (
            f"STALL: the incumbent has not improved by more than the noise band over the last window "
            f"(sigma_t = 1). {draft_slots} candidate slot(s) in round {t} are RESERVED for exploratory "
            f"edits on components never exercised in this run: {untried}."
        )
        if reserved:
            text += (
                f"\nRESERVED EXPLORATION SLOT ACTIVE: this candidate holds a reserved slot and MUST place "
                f"at least one diff-evidenced edit on one of {untried}."
            )
    elif untried:
        text = (
            f"Components not yet exercised in this run: {untried}. Not mandatory this round (sigma_t = 0), "
            f"but measured evidence on them is still missing."
        )
    else:
        text = "Every component in K has been exercised with at least one measured candidate."
    return {
        "t": int(t),
        "sigma": int(stall),
        "untried": untried,
        "m_draft": draft_slots,
        "reserved_slot": reserved,
        "text": text,
    }


def ensure_frontier_initialized(
    workspace: Path,
    rows: Sequence[Mapping[str, Any]],
    *,
    cost_metric: str = "auto",
) -> dict[str, Any]:
    """Load ``runs/rrsi/frontier.json``, seeding it from genesis ``gen/0`` if absent."""
    state_dir = rrsi_state_dir(workspace)
    frontier_path = state_dir / "frontier.json"
    existing = read_json_safe(frontier_path)
    if isinstance(existing, dict) and isinstance(existing.get("incumbent"), dict) and existing.get("trajectory"):
        return existing

    base_row: Mapping[str, Any] | None = None
    for row in rows:
        if (
            str(row.get("genid")) == "0"
            and row.get("purpose") not in {"anchor", "sealed"}
            and isinstance(row.get("score"), (int, float))
            and not isinstance(row.get("score"), bool)
        ):
            base_row = row
    if base_row is None:
        for row in rows:
            if isinstance(row.get("score"), (int, float)) and not isinstance(row.get("score"), bool):
                base_row = row
                break

    base_score = float(base_row["score"]) if base_row is not None else 0.0
    base_cost, _ = (
        extract_eval_cost(workspace, base_row, cost_metric=cost_metric) if base_row is not None else (None, "none")
    )
    base_genid = str(base_row.get("genid") or "0") if base_row is not None else "0"

    frontier: dict[str, Any] = {
        "incumbent": {
            "t": 0,
            "genid": base_genid,
            "S": base_score,
            "C": None if base_cost is None else base_cost,
        },
        "S_star": base_score,
        "trajectory": [
            {
                "t": 0,
                "genid": base_genid,
                "S": base_score,
                "C": None if base_cost is None else base_cost,
            }
        ],
    }
    write_json_atomic(frontier_path, frontier)
    hist = History(state_dir / "history.jsonl")
    if not hist.has_genid("0"):
        hist.append(
            {
                "t": -1,
                "genid": base_genid,
                "variant": "-",
                "edit_id": None,
                "component": None,
                "hypothesis": "H_0 baseline",
                "outcome": "BASELINE",
                "S": base_score,
                "C": None if base_cost is None else base_cost,
                "accepted": True,
                "delta_S": None,
                "delta_C": None,
                "bundle": 0,
            }
        )
    return frontier


def resolve_noise_band_delta(
    workspace: Path,
    rows: Sequence[Mapping[str, Any]],
    *,
    configured_delta: float | None,
    delta_z: float = 2.0,
    fallback_delta: float = 0.017,
) -> tuple[float, dict[str, Any]]:
    """Return ``(delta, metadata)`` from explicit config or cached/bootstrapped ``gen/0`` calibration."""
    if configured_delta is not None and not isinstance(configured_delta, bool):
        val = max(0.0, float(configured_delta))
        return val, {"delta": val, "method": "configured"}

    state_dir = rrsi_state_dir(workspace)
    cal_path = state_dir / "calibration.json"
    cached = read_json_safe(cal_path)
    if isinstance(cached, dict) and isinstance(cached.get("delta"), (int, float)):
        return float(cached["delta"]), cached

    base_rows = [
        row
        for row in rows
        if str(row.get("genid")) == "0"
        and row.get("purpose") not in {"anchor", "sealed"}
        and isinstance(row.get("score"), (int, float))
        and not isinstance(row.get("score"), bool)
    ]
    calibrated = calibrate_delta(base_rows, z=delta_z, fallback_delta=fallback_delta)
    write_json_atomic(cal_path, calibrated)
    return float(calibrated["delta"]), calibrated


def snapshot_before_round(frontier: Mapping[str, Any], t: int) -> tuple[dict[str, Any], float, list[float]]:
    """Return ``(incumbent_at_start_of_round_t, S_star_before_round_t, trajectory_scores_up_to_t)``.

    Ensures all sibling variants ``1a``, ``1b`` within round ``t`` are judged
    against the exact same pre-round incumbent ``H_t`` and ``S*``, even though
    RSIHub's driver evaluates and gates children sequentially.
    """
    raw_traj = frontier.get("trajectory")
    traj_entries = [entry for entry in (raw_traj if isinstance(raw_traj, list) else []) if isinstance(entry, dict)]
    up_to_t = [entry for entry in traj_entries if int(entry.get("t", 0)) <= int(t)]
    if not up_to_t:
        inc = dict(frontier.get("incumbent") or {"t": 0, "genid": "0", "S": 0.0, "C": None})
        score = float(inc.get("S") or 0.0)
        return inc, score, [score]

    up_to_t.sort(key=lambda item: int(item.get("t", 0)))
    # Pad missing intermediate trajectory entries (e.g. if a prior round had all rejections without record updating).
    scores_by_step: list[dict[str, Any]] = []
    cursor = up_to_t[0]
    by_t = {int(entry.get("t", 0)): entry for entry in up_to_t}
    for step in range(0, int(t) + 1):
        if step in by_t:
            cursor = by_t[step]
        scores_by_step.append(cursor)

    inc_entry = dict(scores_by_step[-1])
    s_star = max(float(item.get("S") or 0.0) for item in scores_by_step)
    scores = [float(item.get("S") or 0.0) for item in scores_by_step]
    return inc_entry, s_star, scores


def advance_frontier_for_round(
    workspace: Path,
    *,
    t: int,
    winner_genid: str | None,
    winner_S: float | None,
    winner_C: float | None,
    winner_variant: str | None = None,
    rows: Sequence[Mapping[str, Any]] = (),
    cost_metric: str = "auto",
) -> dict[str, Any]:
    """Update ``frontier.json`` for round ``t -> t + 1`` idempotently."""
    frontier = ensure_frontier_initialized(workspace, rows, cost_metric=cost_metric)
    inc_before, s_star_before, _ = snapshot_before_round(frontier, t)
    raw_traj = [
        entry
        for entry in (frontier.get("trajectory") or [])
        if isinstance(entry, dict) and int(entry.get("t", 0)) <= int(t)
    ]
    # Fill any gaps up to t so trajectory[step] aligns with round step.
    by_t = {int(entry.get("t", 0)): dict(entry) for entry in raw_traj}
    cursor = by_t.get(0) or dict(inc_before)
    rebuilt: list[dict[str, Any]] = []
    for step in range(0, int(t) + 1):
        if step in by_t:
            cursor = by_t[step]
        else:
            cursor = {**cursor, "t": step}
        rebuilt.append(cursor)

    if winner_genid is not None and winner_S is not None:
        new_S = float(winner_S)
        new_C = None if winner_C is None else float(winner_C)
        next_inc: dict[str, Any] = {
            "t": int(t) + 1,
            "genid": str(winner_genid),
            "S": new_S,
            "C": new_C,
        }
        if winner_variant:
            next_inc["variant"] = str(winner_variant)
        new_star = max(float(s_star_before), new_S)
    else:
        new_S = float(inc_before.get("S") or 0.0)
        raw_c = inc_before.get("C")
        new_C = None if raw_c is None else float(raw_c)
        next_inc = {
            "t": int(t) + 1,
            "genid": str(inc_before.get("genid") or "0"),
            "S": new_S,
            "C": new_C,
        }
        new_star = float(s_star_before)

    rebuilt.append(
        {
            "t": int(t) + 1,
            "genid": next_inc["genid"],
            "S": next_inc["S"],
            "C": next_inc["C"],
        }
    )
    updated = {
        "incumbent": next_inc,
        "S_star": new_star,
        "trajectory": rebuilt,
    }
    write_json_atomic(rrsi_state_dir(workspace) / "frontier.json", updated)
    return updated


def load_scoreboard(workspace: Path, limit: int = 20, *, before_round: int | None = None) -> list[dict[str, Any]]:
    """Return the most recent attribution scoreboard entries (Train-safe, zero Gate IDs)."""
    path = rrsi_state_dir(workspace) / "attribution.jsonl"
    if not path.is_file():
        return []
    rows: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        try:
            item = json.loads(stripped)
        except json.JSONDecodeError:
            continue
        if isinstance(item, dict) and (before_round is None or int(item.get("t", 10**9)) < before_round):
            rows.append(item)
    return rows[-max(1, limit) :]
