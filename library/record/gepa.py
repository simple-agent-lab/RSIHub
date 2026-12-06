"""Persist a compact GEPA experience and archive pointers to its evidence."""

# ruff: noqa: E402

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from evolve.frozen import sdk
from evolve.frozen.config import Config
from evolve.frozen.interfaces import OperatorContext, RecordOperator, RecordResult
from library._methods_shared.gepa import load_merge_plan, read_json

CONFIG = Config({})


def _relative(path: Path, workspace: Path) -> str | None:
    return path.relative_to(workspace).as_posix() if path.is_file() else None


class GepaRecord(RecordOperator):
    def annotate(self, child: dict[str, Any], ctx: OperatorContext) -> RecordResult:
        proposal_path = ctx.run_dir / "mutate" / "proposal.json"
        comparison_path = ctx.run_dir / "validate" / "comparison.json"
        dataset_path = ctx.run_dir / "analyze" / "evidence" / "reflective_dataset.json"
        rollout_summary_path = ctx.run_dir / "rollout" / "summary.json"
        proposal = read_json(proposal_path)
        comparison = read_json(comparison_path)
        rollout_summary = read_json(rollout_summary_path)
        merge_plan = load_merge_plan(ctx.run_dir, ctx.workspace, ctx.genid)
        proposal = proposal if isinstance(proposal, dict) else {}
        comparison = comparison if isinstance(comparison, dict) else {}
        rollout_summary = rollout_summary if isinstance(rollout_summary, dict) else {}

        mode = str(
            proposal.get("mode") or ("merge" if merge_plan and merge_plan.get("mode") == "merge" else "reflective")
        )
        merge_parents: list[str] | None = None
        merge_ancestor: str | None = None
        component_sources: dict[str, str] | None = None
        if mode == "merge":
            parent_a = proposal.get("parent_a") or (merge_plan or {}).get("parent_a")
            parent_b = proposal.get("parent_b") or (merge_plan or {}).get("parent_b")
            if parent_a and parent_b:
                merge_parents = [str(parent_a), str(parent_b)]
            ancestor = proposal.get("ancestor") or (merge_plan or {}).get("ancestor")
            if ancestor:
                merge_ancestor = str(ancestor)
            raw_sources = proposal.get("component_sources") or (merge_plan or {}).get("component_sources")
            if isinstance(raw_sources, dict):
                component_sources = {str(k): str(v) for k, v in raw_sources.items()}

        experience: dict[str, Any] = {
            "genid": child.get("genid") or ctx.genid,
            "parent": child.get("parent") or ctx.parent,
            "mode": mode,
            "status": child.get("status"),
            "score": child.get("score"),
            "components": proposal.get("components", []),
            "paths": proposal.get("paths", []),
            "minibatch": {
                key: comparison.get(key)
                for key in (
                    "criterion",
                    "incomplete_policy",
                    "valid_coverage",
                    "parent_total",
                    "child_total",
                    "delta",
                    "accepted",
                )
                if key in comparison
            },
            "artifacts": {
                "reflective_dataset": _relative(dataset_path, ctx.workspace),
                "proposal": _relative(proposal_path, ctx.workspace),
                "comparison": _relative(comparison_path, ctx.workspace),
            },
        }
        if merge_parents is not None:
            experience["merge_parents"] = merge_parents
        if merge_ancestor is not None:
            experience["merge_ancestor"] = merge_ancestor
        if component_sources is not None:
            experience["component_sources"] = component_sources
        if proposal.get("skip_reason"):
            experience["skip_reason"] = proposal["skip_reason"]
        if "resample_attempts" in rollout_summary:
            experience["resample_attempts"] = rollout_summary["resample_attempts"]

        path = ctx.run_dir / "record" / "gepa-experience.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(experience, indent=2, sort_keys=True) + "\n")

        gepa_fields: dict[str, Any] = {
            "mode": mode,
            "components": experience["components"],
            "train_score_before": comparison.get("parent_total"),
            "train_score_after": comparison.get("child_total"),
            "train_delta": comparison.get("delta"),
            "accepted_on_train": comparison.get("accepted"),
            "experience_record": path.relative_to(ctx.workspace).as_posix(),
        }
        if merge_parents is not None:
            gepa_fields["merge_parents"] = merge_parents
        if merge_ancestor is not None:
            gepa_fields["merge_ancestor"] = merge_ancestor
        if component_sources is not None:
            gepa_fields["component_sources"] = component_sources
        if "valid_coverage" in comparison:
            gepa_fields["valid_coverage"] = comparison["valid_coverage"]
        if proposal.get("skip_reason"):
            gepa_fields["skip_reason"] = proposal["skip_reason"]
        if "resample_attempts" in rollout_summary:
            gepa_fields["resample_attempts"] = rollout_summary["resample_attempts"]

        return RecordResult(fields={"gepa": gepa_fields})


if __name__ == "__main__":
    sdk.main(GepaRecord, config_schema=CONFIG)
