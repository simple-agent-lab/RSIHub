"""Build GEPA reflective datasets from Harbor rollout cases."""

# ruff: noqa: E402

from __future__ import annotations

import json
import re
from collections import Counter
from pathlib import Path
from typing import Any

from evolve.frozen import sdk
from evolve.frozen.config import Config, custom, integer
from evolve.frozen.interfaces import AnalyzeOperator, AnalyzeResult, OperatorContext
from library._methods_shared.gepa import component_paths, load_merge_plan, normalize_components, read_json

CONFIG = Config(
    {
        "components": custom(
            normalize_components,
            exported_type="object",
            required=True,
            description="Named candidate components and their relative paths.",
        ),
        "max_cases": integer(default=32, minimum=1),
        "field_limit": integer(default=4000, minimum=1),
    }
)


def _write_json(path: Path, payload: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n")


def _clip(value: object, limit: int) -> object:
    if isinstance(value, str):
        return value if len(value) <= limit else value[:limit] + f"\n...[truncated {len(value) - limit} chars]..."
    if isinstance(value, list):
        return [_clip(item, limit) for item in value]
    if isinstance(value, dict):
        return {str(key): _clip(item, limit) for key, item in value.items()}
    return value


def _component_filename(index: int, name: str) -> str:
    stem = re.sub(r"[^A-Za-z0-9_.-]", "_", name).strip("._-") or "component"
    return f"{index:02d}-{stem}.json"


def reflective_record(case: dict[str, Any], field_limit: int) -> dict[str, Any]:
    reward = case.get("reward")
    score = float(reward) if isinstance(reward, (int, float)) and not isinstance(reward, bool) else 0.0
    return {
        "Inputs": {
            "task_id": case.get("task_name") or case.get("trial_name"),
            "instruction": _clip(case.get("instruction") or "", field_limit),
        },
        "Generated Outputs": {
            "agent_messages": _clip(case.get("agent_messages") or [], field_limit),
            "ordered_events": _clip(case.get("trajectory_events") or case.get("events") or [], field_limit),
            "tool_calls": _clip(case.get("tool_calls") or [], field_limit),
            "tool_results": _clip(case.get("observations") or [], field_limit),
            "raw_agent_output": _clip(case.get("raw_agent_output") or "", field_limit),
        },
        "Feedback": {
            "outcome": case.get("outcome"),
            "natural_language_feedback": _clip(case.get("feedback") or {}, field_limit),
            "verifier_output": _clip(case.get("verifier_output") or "", field_limit),
            "verifier_rewards": _clip(case.get("verifier_rewards") or {}, field_limit),
            "exception": _clip(case.get("exception") or {}, field_limit),
        },
        "Scores (Higher is Better)": {"reward": score},
    }


class GepaAnalyze(AnalyzeOperator):
    def analyze(self, checkout: Path, ctx: OperatorContext) -> AnalyzeResult:
        del checkout
        components = component_paths(ctx.config)
        root = ctx.run_dir / "analyze" / "evidence"

        merge_plan = load_merge_plan(ctx.run_dir, ctx.workspace, ctx.genid)
        if merge_plan is not None and merge_plan.get("mode") == "merge":
            manifest = {
                "analyze_operator": "gepa",
                "mode": "merge",
                "merge_plan": merge_plan,
                "components": components,
                "component_evidence": {},
            }
            _write_json(root / "manifest.json", manifest)
            note = (
                "# GEPA Pareto Merge Generation\n\n"
                f"Scheduled deterministic merge of `gen/{merge_plan.get('parent_a')}` and "
                f"`gen/{merge_plan.get('parent_b')}` from common ancestor `gen/{merge_plan.get('ancestor')}`.\n"
            )
            (root / "selected.md").write_text(note, encoding="utf-8")
            (ctx.run_dir / "analyze" / "feedback.md").write_text(note, encoding="utf-8")
            return AnalyzeResult(
                summary={
                    "operator": "gepa",
                    "mode": "merge",
                    "cases": 0,
                    "usable_cases": 0,
                    "components": list(components),
                },
                artifacts=[
                    "analyze/feedback.md",
                    "analyze/evidence/manifest.json",
                    "analyze/evidence/selected.md",
                ],
            )

        rollout_summary = read_json(ctx.run_dir / "rollout" / "summary.json")
        if isinstance(rollout_summary, dict) and rollout_summary.get("skip_mutation") is True:
            manifest = {
                "analyze_operator": "gepa",
                "mode": "skip_perfect",
                "skip_reason": "all_perfect_minibatch",
                "components": components,
                "component_evidence": {},
            }
            _write_json(root / "manifest.json", manifest)
            note = (
                "# GEPA Skip Perfect Minibatch\n\n"
                "All sampled minibatch attempts achieved the perfect score threshold; "
                "reflective mutation will be skipped.\n"
            )
            (root / "selected.md").write_text(note, encoding="utf-8")
            (ctx.run_dir / "analyze" / "feedback.md").write_text(note, encoding="utf-8")
            return AnalyzeResult(
                summary={
                    "operator": "gepa",
                    "mode": "skip_perfect",
                    "skip_mutation": True,
                    "cases": int(rollout_summary.get("tasks_observed") or 0),
                    "usable_cases": 0,
                    "components": list(components),
                },
                artifacts=[
                    "analyze/feedback.md",
                    "analyze/evidence/manifest.json",
                    "analyze/evidence/selected.md",
                ],
            )

        payload = read_json(ctx.run_dir / "rollout" / "cases.json")
        cases = [case for case in payload if isinstance(case, dict)] if isinstance(payload, list) else []
        maximum = max(1, int(ctx.config.get("max_cases", 32)))
        field_limit = max(1, int(ctx.config.get("field_limit", 4000)))
        usable = cases[:maximum]
        records = [reflective_record(case, field_limit) for case in usable]
        dataset = {name: records for name in components}
        _write_json(root / "reflective_dataset.json", dataset)
        _write_json(root / "raw_traces.json", usable)
        component_evidence: dict[str, dict[str, Any]] = {}
        component_artifacts: list[str] = []
        for index, (name, paths) in enumerate(components.items()):
            relative = Path("reflection") / _component_filename(index, name)
            _write_json(root / relative, records)
            component_evidence[name] = {
                "paths": paths,
                "records": len(records),
                "file": relative.as_posix(),
            }
            component_artifacts.append(f"analyze/evidence/{relative.as_posix()}")
        outcomes = Counter(str(case.get("outcome") or "unknown") for case in cases)
        metrics = {
            "trials": len(cases),
            "usable_trials": len(usable),
            "outcomes": dict(sorted(outcomes.items())),
            "components": {name: len(records) for name in components},
            "per_task": [
                {
                    "task_name": case.get("task_name"),
                    "outcome": case.get("outcome"),
                    "reward": case.get("reward"),
                }
                for case in cases
            ],
        }
        _write_json(root / "metrics.json", metrics)
        manifest = {
            "analyze_operator": "gepa",
            "mode": "reflective",
            "source": "rollout/cases.json",
            "components": components,
            "component_evidence": component_evidence,
            "reflective_dataset": "reflective_dataset.json",
            "excluded_outcomes": [],
        }
        _write_json(root / "manifest.json", manifest)
        selected = (
            "# GEPA Reflective Dataset\n\n"
            f"Built {len(records)} usable examples from {len(cases)} Harbor trials.\n\n"
            "Each component receives the task input, generated messages and ordered tool trajectory, "
            "natural-language verifier feedback, exception details, and execution reward. "
            "When present, `Feedback.natural_language_feedback` is the primary mutation signal; "
            "the reward is only a completion signal, not a quality score.\n\n"
            "## Components\n\n"
            + "\n".join(
                f"- `{name}` ({len(records)} examples): {', '.join(paths)}" for name, paths in components.items()
            )
            + "\n\n## Outcomes\n\n```json\n"
            + json.dumps(metrics["outcomes"], indent=2, sort_keys=True)
            + "\n```\n"
        )
        feedback_messages = []
        for case in cases:
            feedback = case.get("feedback")
            if not isinstance(feedback, dict):
                continue
            message = str(feedback.get("message") or "").strip()
            if message:
                task_name = str(case.get("task_name") or case.get("trial_name") or "unknown-task")
                feedback_messages.append(f"### {task_name}\n\n{_clip(message, field_limit)}")
        if feedback_messages:
            selected += "\n## Natural-language verifier feedback\n\n" + "\n\n".join(feedback_messages) + "\n"
        (root / "selected.md").write_text(selected)
        (ctx.run_dir / "analyze" / "feedback.md").write_text(selected)
        artifacts = [
            "analyze/feedback.md",
            "analyze/evidence/manifest.json",
            "analyze/evidence/reflective_dataset.json",
            "analyze/evidence/raw_traces.json",
            "analyze/evidence/metrics.json",
            "analyze/evidence/selected.md",
            *component_artifacts,
        ]
        return AnalyzeResult(
            summary={
                "operator": "gepa",
                "mode": "reflective",
                "cases": len(cases),
                "usable_cases": len(usable),
                "components": list(components),
            },
            artifacts=artifacts,
        )


if __name__ == "__main__":
    sdk.main(GepaAnalyze, config_schema=CONFIG)
