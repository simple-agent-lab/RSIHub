"""Validate a GEPA proposal on the exact Harbor minibatch used by its parent."""

# ruff: noqa: E402

from __future__ import annotations

import json
import math
from collections import defaultdict
from pathlib import Path
from typing import Any

from evolve.frozen import sdk
from evolve.frozen.config import Config, boolean, integer, number, string
from evolve.frozen.config import object as object_field
from evolve.frozen.interfaces import OperatorContext, ValidateOperator, ValidateResult
from library._methods_shared.gepa import load_merge_plan, read_json
from library._shared.harbor import HarborRollout


def _validate_config(config: dict[str, object]) -> None:
    for key in (
        "agent_setup_timeout_multiplier",
        "agent_timeout_multiplier",
        "verifier_timeout_multiplier",
    ):
        if key in config and float(config[key]) <= 0:
            raise ValueError(f"{key} must be positive")
    if "min_valid_coverage" in config:
        coverage = float(config["min_valid_coverage"])
        if not math.isfinite(coverage) or coverage <= 0.0 or coverage > 1.0:
            raise ValueError("min_valid_coverage must be in (0, 1]")


CONFIG = Config(
    {
        "criterion": string(
            default="strict",
            choices=("strict", "non_decreasing"),
        ),
        "agent_error_as_zero": boolean(
            description="Treat agent_error outcomes without numeric reward (e.g. AgentTimeoutError) as 0.0.",
        ),
        "incomplete_policy": string(
            choices=("reject_any", "paired_valid", "zero"),
            description="How to score/filter infra_error or incomplete tasks during minibatch comparison.",
        ),
        "min_valid_coverage": number(
            description="Minimum fraction of paired valid tasks required under incomplete_policy='paired_valid'.",
        ),
        "merge_validation": string(
            choices=("passthrough",),
            description="Validation behavior for deterministic GEPA Pareto merge proposals.",
        ),
        "n_concurrent": integer(minimum=1),
        "agent_setup_timeout_multiplier": number(),
        "agent_timeout_multiplier": number(),
        "verifier_timeout_multiplier": number(),
        "max_retries": integer(minimum=0),
        "environment": string(),
        "environment_kwargs": object_field(additional_properties=True),
    },
    refine=_validate_config,
)

_VALIDATE_ONLY_KEYS = frozenset(
    {
        "variant",
        "timeout_s",
        "criterion",
        "agent_error_as_zero",
        "incomplete_policy",
        "min_valid_coverage",
        "merge_validation",
    }
)


def _write_json(path: Path, payload: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n")


def _cases(path: Path) -> list[dict[str, Any]]:
    payload = read_json(path)
    return (
        [{str(key): value for key, value in row.items()} for row in payload if isinstance(row, dict)]
        if isinstance(payload, list)
        else []
    )


def _case_score(
    case: dict[str, Any],
    *,
    agent_error_as_zero: bool = False,
    zero_all_unscorable: bool = False,
) -> float | None:
    outcome = str(case.get("outcome") or "")
    reward = case.get("reward")
    if outcome not in {"infra_error", "incomplete"} and (
        isinstance(reward, (int, float)) and not isinstance(reward, bool) and math.isfinite(float(reward))
    ):
        return float(reward)
    if outcome == "agent_error" and agent_error_as_zero:
        return 0.0
    if zero_all_unscorable:
        return 0.0
    return None


def _task_scores(
    cases: list[dict[str, Any]],
    *,
    agent_error_as_zero: bool = False,
    zero_all_unscorable: bool = False,
) -> dict[str, float]:
    grouped: dict[str, list[float]] = defaultdict(list)
    for case in cases:
        task_name = str(case.get("task_name") or "")
        if not task_name:
            continue
        score = _case_score(
            case,
            agent_error_as_zero=agent_error_as_zero,
            zero_all_unscorable=zero_all_unscorable,
        )
        if score is None:
            continue
        grouped[task_name].append(score)
    return {task_name: sum(values) / len(values) for task_name, values in grouped.items()}


def _task_names(cases: list[dict[str, Any]]) -> list[str]:
    return list(
        dict.fromkeys(
            str(case.get("task_name"))
            for case in cases
            if isinstance(case.get("task_name"), str) and case.get("task_name")
        )
    )


def _unscorable_cases(
    cases: list[dict[str, Any]],
    *,
    agent_error_as_zero: bool = False,
    zero_all_unscorable: bool = False,
) -> list[str]:
    unscorable = []
    for case in cases:
        score = _case_score(
            case,
            agent_error_as_zero=agent_error_as_zero,
            zero_all_unscorable=zero_all_unscorable,
        )
        if score is None:
            unscorable.append(str(case.get("task_name") or case.get("trial_name") or "unknown"))
    return unscorable


def _infra_cases(cases: list[dict[str, Any]]) -> list[str]:
    return [
        str(case.get("task_name") or case.get("trial_name") or "unknown")
        for case in cases
        if case.get("outcome") in {"infra_error", "incomplete"}
    ]


def _agent_error_cases(cases: list[dict[str, Any]]) -> list[str]:
    return [
        str(case.get("task_name") or case.get("trial_name") or "unknown")
        for case in cases
        if case.get("outcome") == "agent_error"
    ]


class MinibatchImprovementValidate(ValidateOperator):
    def validate(self, checkout: Path, ctx: OperatorContext) -> ValidateResult:
        merge_plan = load_merge_plan(ctx.run_dir, ctx.workspace, ctx.genid)
        if merge_plan is not None and merge_plan.get("mode") == "merge":
            merge_validation = str(ctx.config.get("merge_validation") or "passthrough")
            if merge_validation != "passthrough":
                raise ValueError("merge_validation must be 'passthrough'")
            comparison = {
                "mode": "merge",
                "merge_validation": merge_validation,
                "parent_a": merge_plan.get("parent_a"),
                "parent_b": merge_plan.get("parent_b"),
                "ancestor": merge_plan.get("ancestor"),
                "component_sources": merge_plan.get("component_sources", {}),
                "accepted": True,
                "comparison_complete": True,
            }
            _write_json(ctx.run_dir / "validate" / "comparison.json", comparison)
            return ValidateResult(
                accept=True,
                reason="GEPA deterministic Pareto merge passed through to canonical Gate evaluation",
                artifacts=["validate/comparison.json"],
            )

        incomplete_policy = str(ctx.config.get("incomplete_policy") or "reject_any")
        if incomplete_policy not in {"reject_any", "paired_valid", "zero"}:
            raise ValueError("incomplete_policy must be 'reject_any', 'paired_valid', or 'zero'")
        zero_all = incomplete_policy == "zero"
        agent_error_as_zero = bool(ctx.config.get("agent_error_as_zero", False)) or zero_all
        min_valid_coverage = float(ctx.config.get("min_valid_coverage", 0.5))

        parent_path = ctx.run_dir / "rollout" / "cases.json"
        parent_cases = _cases(parent_path)
        if not parent_cases:
            raise SystemExit(f"GEPA validation requires parent Harbor cases: {parent_path}")
        parent_task_names = _task_names(parent_cases)
        if not parent_task_names:
            raise SystemExit("GEPA parent minibatch contains no named tasks")
        parent_infra = _infra_cases(parent_cases)
        parent_agent_errors = _agent_error_cases(parent_cases)
        parent_unscorable = _unscorable_cases(
            parent_cases,
            agent_error_as_zero=agent_error_as_zero,
            zero_all_unscorable=zero_all,
        )
        parent_scores = _task_scores(
            parent_cases,
            agent_error_as_zero=agent_error_as_zero,
            zero_all_unscorable=zero_all,
        )

        child_run_dir = ctx.run_dir / "validate" / "child-eval"
        child_config = {key: value for key, value in ctx.config.items() if key not in _VALIDATE_ONLY_KEYS}
        child_config.update(
            {
                "split": "train",
                "task_names": parent_task_names,
                "budget_tasks": len(parent_task_names),
            }
        )
        child_ctx = OperatorContext(
            workspace=ctx.workspace,
            checkout=checkout,
            run_dir=child_run_dir,
            genid=f"{ctx.genid}-gepa-child",
            parent=ctx.parent,
            round=ctx.round,
            fan_out=ctx.fan_out,
            config=child_config,
            rng=ctx.rng,
            timeout_s=ctx.timeout_s,
        )
        rollout_result = HarborRollout().rollout(checkout, child_ctx)
        _write_json(child_run_dir / "rollout" / "summary.json", rollout_result.summary)
        _write_json(child_run_dir / "rollout" / "artifacts.json", rollout_result.artifacts)
        child_cases_path = child_run_dir / "rollout" / "cases.json"
        child_cases = _cases(child_cases_path)
        child_infra = _infra_cases(child_cases)
        child_agent_errors = _agent_error_cases(child_cases)
        child_unscorable = _unscorable_cases(
            child_cases,
            agent_error_as_zero=agent_error_as_zero,
            zero_all_unscorable=zero_all,
        )
        child_scores = _task_scores(
            child_cases,
            agent_error_as_zero=agent_error_as_zero,
            zero_all_unscorable=zero_all,
        )
        child_task_names = _task_names(child_cases)
        if set(child_task_names) != set(parent_task_names):
            missing = sorted(set(parent_task_names) - set(child_task_names))
            extra = sorted(set(child_task_names) - set(parent_task_names))
            raise SystemExit(f"GEPA child minibatch mismatch; missing={missing}, extra={extra}")

        shared_valid_tasks = [name for name in parent_task_names if name in parent_scores and name in child_scores]
        valid_coverage = len(shared_valid_tasks) / len(parent_task_names)

        if incomplete_policy == "paired_valid":
            parent_total = sum(parent_scores[name] for name in shared_valid_tasks)
            child_total = sum(child_scores[name] for name in shared_valid_tasks)
            comparison_complete = len(shared_valid_tasks) >= 1 and valid_coverage >= min_valid_coverage
        elif incomplete_policy == "zero":
            parent_total = sum(parent_scores.values())
            child_total = sum(child_scores.values())
            comparison_complete = True
        else:
            parent_total = sum(parent_scores.values())
            child_total = sum(child_scores.values())
            comparison_complete = not parent_unscorable and not child_unscorable

        criterion = str(ctx.config.get("criterion") or "strict")
        if criterion == "strict":
            score_accept = child_total > parent_total
        elif criterion == "non_decreasing":
            score_accept = child_total >= parent_total
        else:
            raise ValueError("criterion must be 'strict' or 'non_decreasing'")

        accept = comparison_complete and score_accept
        comparison = {
            "mode": "reflective",
            "criterion": criterion,
            "incomplete_policy": incomplete_policy,
            "agent_error_as_zero": agent_error_as_zero,
            "min_valid_coverage": min_valid_coverage,
            "task_names": parent_task_names,
            "shared_valid_tasks": shared_valid_tasks,
            "valid_coverage": round(valid_coverage, 6),
            "parent_scores": parent_scores,
            "child_scores": child_scores,
            "parent_total": parent_total,
            "child_total": child_total,
            "delta": child_total - parent_total,
            "accepted": accept,
            "comparison_complete": comparison_complete,
            "parent_infra_cases": parent_infra,
            "child_infra_cases": child_infra,
            "parent_agent_error_cases": parent_agent_errors,
            "child_agent_error_cases": child_agent_errors,
            "parent_unscorable_cases": parent_unscorable,
            "child_unscorable_cases": child_unscorable,
        }
        root = ctx.run_dir / "validate"
        _write_json(root / "comparison.json", comparison)
        _write_json(root / "parent-cases.json", parent_cases)
        _write_json(root / "child-cases.json", child_cases)
        if not comparison_complete:
            if incomplete_policy == "paired_valid":
                reason = (
                    f"GEPA minibatch comparison is incomplete: paired valid coverage "
                    f"{len(shared_valid_tasks)}/{len(parent_task_names)} ({valid_coverage:.1%}) "
                    f"< {min_valid_coverage:.1%}"
                )
            else:
                reason = "GEPA minibatch comparison is incomplete due to infrastructure or missing reward results"
        elif accept:
            reason = f"GEPA minibatch improved by {child_total - parent_total:.6g}"
        else:
            reason = f"GEPA minibatch did not improve: delta {child_total - parent_total:.6g}"
        return ValidateResult(
            accept=accept,
            reason=reason,
            artifacts=[
                "validate/comparison.json",
                "validate/parent-cases.json",
                "validate/child-cases.json",
                "validate/child-eval/rollout/summary.json",
                "validate/child-eval/rollout/cases.json",
                "validate/child-eval/rollout/harbor.log",
            ],
        )


if __name__ == "__main__":
    sdk.main(MinibatchImprovementValidate, config_schema=CONFIG)
