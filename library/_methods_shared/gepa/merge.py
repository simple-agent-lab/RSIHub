"""System-aware Pareto merge planning (GEPA Algorithm 3/4 / MergeProposer)."""

from __future__ import annotations

import json
import random
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from .components import read_component_snapshot


def _generation_number(genid: str) -> int:
    match = re.match(r"(\d+)", str(genid).strip())
    return int(match.group(1)) if match else 0


def build_lineage(rows: list[dict[str, Any]]) -> dict[str, set[str]]:
    """Reconstruct the candidate parent DAG (single-parent and merge dual-parent rows)."""
    parents_map: dict[str, set[str]] = {}
    for row in rows:
        genid = str(row.get("genid") or "").strip()
        if not genid:
            continue
        parents = parents_map.setdefault(genid, set())
        direct_parent = row.get("parent")
        if direct_parent is not None:
            parent_id = str(direct_parent).strip()
            if parent_id and parent_id != genid:
                parents.add(parent_id)
        gepa = row.get("gepa")
        if isinstance(gepa, Mapping):
            merge_parents = gepa.get("merge_parents")
            if isinstance(merge_parents, list):
                for item in merge_parents:
                    parent_id = str(item).strip()
                    if parent_id and parent_id != genid:
                        parents.add(parent_id)
    return parents_map


def ancestors_of(genid: str, parents_map: Mapping[str, set[str]]) -> set[str]:
    """Return all strict ancestors of `genid` in the lineage DAG."""
    visited: set[str] = set()
    stack = list(parents_map.get(genid, ()))
    while stack:
        current = stack.pop()
        if current in visited or current == genid:
            continue
        visited.add(current)
        stack.extend(parents_map.get(current, ()))
    return visited


def scan_prior_merge_plans(workspace: Path, current_gen: int) -> tuple[int, set[tuple[str, str, str]]]:
    """Count prior merge attempts and collect tried (min_ab, max_ab, ancestor) triplets."""
    runs_dir = workspace / "runs"
    if not runs_dir.is_dir():
        return 0, set()
    attempted = 0
    triplets: set[tuple[str, str, str]] = set()
    for plan_file in sorted(runs_dir.glob("gen-*/select/merge_plan.json")):
        gen_dir_name = plan_file.parent.parent.name
        match = re.fullmatch(r"gen-(\d+)", gen_dir_name)
        if not match:
            continue
        gen_num = int(match.group(1))
        if gen_num >= current_gen:
            continue
        try:
            payload = json.loads(plan_file.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            continue
        if not isinstance(payload, dict) or payload.get("mode") != "merge":
            continue
        attempted += 1
        parent_a = str(payload.get("parent_a") or "").strip()
        parent_b = str(payload.get("parent_b") or "").strip()
        ancestor = str(payload.get("ancestor") or "").strip()
        if parent_a and parent_b and ancestor:
            pair = (min(parent_a, parent_b), max(parent_a, parent_b), ancestor)
            triplets.add(pair)
    return attempted, triplets


def count_accepted_reflective_parents(valid_parents: list[dict[str, Any]]) -> int:
    count = 0
    for row in valid_parents:
        genid = str(row.get("genid") or "").strip()
        if not genid or genid == "0":
            continue
        gepa = row.get("gepa")
        if isinstance(gepa, Mapping) and gepa.get("mode") == "merge":
            continue
        count += 1
    return count


def _numeric_score(value: object) -> float | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    return None


def plan_pareto_merge(
    *,
    workspace: Path,
    rows: list[dict[str, Any]],
    valid_parents: list[dict[str, Any]],
    weights: Mapping[str, int],
    aggregate_scores: Mapping[str, float],
    components: Mapping[str, list[str]],
    genid: str,
    max_merge_invocations: int,
    rng: random.Random,
) -> dict[str, Any]:
    """Select an eligible Pareto merge triplet (parent_a, parent_b, ancestor) if due.

    Returns a merge_plan dict with mode == 'merge' on success, or mode == 'reflective'
    with a diagnostic reason when falling back to standard reflective mutation.
    """
    current_gen = _generation_number(genid)
    merges_attempted, attempted_triplets = scan_prior_merge_plans(workspace, current_gen)
    accepted_reflective = count_accepted_reflective_parents(valid_parents)
    merges_due = max(0, accepted_reflective - merges_attempted)

    def _fallback(reason: str) -> dict[str, Any]:
        return {
            "mode": "reflective",
            "reason": reason,
            "merges_attempted_before": merges_attempted,
            "max_merge_invocations": max_merge_invocations,
            "merges_due": merges_due,
        }

    if max_merge_invocations <= 0 or merges_attempted >= max_merge_invocations:
        return _fallback("max_merge_invocations reached")
    if merges_due < 1:
        return _fallback("no new reflective parent since last merge")
    dominators = sorted(weights)
    if len(dominators) < 2:
        return _fallback("fewer than 2 pareto dominators")
    if len(components) < 2:
        return _fallback("fewer than 2 components configured for merge")

    parents_map = build_lineage(rows)
    ancestors_cache: dict[str, set[str]] = {candidate: ancestors_of(candidate, parents_map) for candidate in dominators}
    score_by_id: dict[str, float] = dict(aggregate_scores)
    for row in rows:
        row_id = str(row.get("genid") or "").strip()
        if row_id and row_id not in score_by_id:
            parsed = _numeric_score(row.get("score"))
            if parsed is not None:
                score_by_id[row_id] = parsed

    snapshot_cache: dict[str, dict[str, list[dict[str, Any]]] | None] = {}

    def _snapshot(candidate: str) -> dict[str, list[dict[str, Any]]] | None:
        if candidate not in snapshot_cache:
            snapshot_cache[candidate] = read_component_snapshot(workspace, f"gen/{candidate}", components)
        return snapshot_cache[candidate]

    eligible: list[dict[str, Any]] = []
    for left_index, left in enumerate(dominators):
        for right in dominators[left_index + 1 :]:
            if left in ancestors_cache[right] or right in ancestors_cache[left]:
                continue
            left_score = score_by_id.get(left)
            right_score = score_by_id.get(right)
            if left_score is None or right_score is None:
                continue
            common_ancestors = sorted(ancestors_cache[left] & ancestors_cache[right])
            if not common_ancestors:
                continue
            snap_left = _snapshot(left)
            snap_right = _snapshot(right)
            if snap_left is None or snap_right is None:
                continue

            for ancestor in common_ancestors:
                triplet_key = (min(left, right), max(left, right), ancestor)
                if triplet_key in attempted_triplets:
                    continue
                ancestor_score = score_by_id.get(ancestor)
                if ancestor_score is None or ancestor_score > min(left_score, right_score):
                    continue
                snap_anc = _snapshot(ancestor)
                if snap_anc is None:
                    continue

                # Order parent_a as the higher-scoring (then higher-weight) parent
                if (left_score, weights.get(left, 0), left) >= (right_score, weights.get(right, 0), right):
                    parent_a, parent_b = left, right
                    score_a, score_b = left_score, right_score
                    snap_a, snap_b = snap_left, snap_right
                else:
                    parent_a, parent_b = right, left
                    score_a, score_b = right_score, left_score
                    snap_a, snap_b = snap_right, snap_left

                changed_a = sorted(k for k in components if snap_a[k] != snap_anc[k])
                changed_b = sorted(k for k in components if snap_b[k] != snap_anc[k])
                only_a = set(changed_a) - set(changed_b)
                only_b = set(changed_b) - set(changed_a)
                # Official desirability check: each branch contributes at least one
                # component change where the other branch stayed at the common ancestor.
                if not only_a or not only_b:
                    continue

                component_sources: dict[str, str] = {}
                for comp_name in components:
                    in_a = comp_name in changed_a
                    in_b = comp_name in changed_b
                    if in_a and not in_b:
                        component_sources[comp_name] = parent_a
                    elif in_b and not in_a:
                        component_sources[comp_name] = parent_b
                    elif in_a and in_b:
                        component_sources[comp_name] = parent_a
                    else:
                        component_sources[comp_name] = ancestor

                eligible.append(
                    {
                        "mode": "merge",
                        "parent_a": parent_a,
                        "parent_b": parent_b,
                        "ancestor": ancestor,
                        "parent_a_score": score_a,
                        "parent_b_score": score_b,
                        "ancestor_score": ancestor_score,
                        "component_sources": component_sources,
                        "changed_a": changed_a,
                        "changed_b": changed_b,
                        "triplet_key": list(triplet_key),
                        "merges_attempted_before": merges_attempted,
                        "max_merge_invocations": max_merge_invocations,
                        "merges_due": merges_due,
                    }
                )

    if not eligible:
        return _fallback("no complementary pareto merge triplet available")
    return rng.choice(eligible)
