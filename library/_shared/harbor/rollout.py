"""Orchestrate one Harbor rollout from task selection through evidence summary."""

from __future__ import annotations

import json
import math
import os
import re
from pathlib import Path
from typing import Any

from evolve.frozen.interfaces import OperatorContext, RolloutOperator, RolloutResult
from evolve.host_runtime import uv_run
from evolve.integrations.harbor._runtime_plan import resolve_mounts, write_compose_plan, write_mount_plan
from evolve.integrations.harbor._time_budget import summarize_time_budgets
from evolve.runtime.uv import candidate_runtime_config
from evolve.splits import load_manifest

from .evidence import (
    _OUTCOME_ORDER,
    _batch_failure_case,
    _load_eval_env,
    _with_missing_result_placeholders,
    _write_json,
    collect_cases,
    execution_error_summary,
    require_rollout_cases,
)
from .execution import (
    SKILL_DRAFTS_CONTAINER_DIR,
    _append_agent_env,
    _batch_command,
    _collect_skill_drafts,
    _completed_rollout,
    _configured_max_retries,
    _float_value,
    _jobs_root,
    _nonnegative_int,
    _positive_int,
    _reset_directory,
    _resolve_epoch_batch_index,
    _run_harbor,
    _select_train_tasks,
)
from .state import build_harbor_state


def _load_merge_plan(ctx: OperatorContext) -> dict[str, Any] | None:
    """Read select/merge_plan.json directly without importing method-specific helpers."""
    candidates = [ctx.run_dir / "select" / "merge_plan.json"]
    match = re.match(r"(\d+)", str(ctx.genid).strip())
    if match:
        candidates.append(ctx.workspace / "runs" / f"gen-{match.group(1)}" / "select" / "merge_plan.json")
    for path in candidates:
        if not path.is_file():
            continue
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            continue
        if isinstance(payload, dict):
            return payload
    return None


def _is_perfect_batch(cases: list[dict[str, Any]], expected_count: int, perfect_score: float) -> bool:
    if expected_count <= 0 or len(cases) != expected_count:
        return False
    for case in cases:
        if case.get("outcome") != "passed":
            return False
        reward = case.get("reward")
        if not isinstance(reward, (int, float)) or isinstance(reward, bool):
            return False
        score = float(reward)
        if not math.isfinite(score) or score < perfect_score:
            return False
    return True


class HarborRollout(RolloutOperator):
    def rollout(self, checkout: Path, ctx: OperatorContext) -> RolloutResult:
        if completed := _completed_rollout(ctx):
            return completed
        rollout_dir = ctx.run_dir / "rollout"
        if ctx.config.get("skip_rollout_on_merge") is True:
            merge_plan = _load_merge_plan(ctx)
            if merge_plan is not None and merge_plan.get("mode") == "merge":
                rollout_dir.mkdir(parents=True, exist_ok=True)
                (rollout_dir / "harbor.log").write_text("skipped: gepa_merge_passthrough\n", encoding="utf-8")
                _write_json(rollout_dir / "cases.json", [])
                _write_json(
                    rollout_dir / "harbor-state.json",
                    {
                        "schema_version": 1,
                        "generation": str(ctx.genid),
                        "role": "train",
                        "skipped": True,
                        "reason": "gepa_merge_passthrough",
                        "cases": [],
                    },
                )
                return RolloutResult(
                    summary={
                        "variant": "harbor",
                        "split": "train",
                        "skipped": True,
                        "reason": "gepa_merge_passthrough",
                        "tasks_requested": 0,
                        "tasks_observed": 0,
                        "passed": 0,
                        "failed": 0,
                        "merge_plan": {
                            "parent_a": merge_plan.get("parent_a"),
                            "parent_b": merge_plan.get("parent_b"),
                            "ancestor": merge_plan.get("ancestor"),
                        },
                    },
                    artifacts=[
                        "rollout/harbor.log",
                        "rollout/cases.json",
                        "rollout/harbor-state.json",
                    ],
                )
        harbor, harbor_env = uv_run(ctx.workspace, "harbor")
        eval_env = _load_eval_env(checkout)
        dedicated_tasks = ctx.config.get("path") or os.environ.get("EVOLVE_HARBOR_ROLLOUT_TASKS")
        manifest_path = checkout / "evaluator" / "splits.json"
        try:
            manifest = load_manifest(manifest_path)
        except RuntimeError:
            manifest = {}
        if dedicated_tasks and manifest.get("resolved"):
            raise SystemExit(
                "operators.rollout.path bypasses the frozen dataset split; remove it and use evaluator.dataset"
            )
        tasks = str(dedicated_tasks or eval_env.get("EVOLVE_HARBOR_TASKS") or "")
        agent = str(ctx.config.get("agent") or eval_env.get("EVOLVE_HARBOR_AGENT") or "")
        if not tasks:
            raise SystemExit(
                "harbor rollout requires evaluator.dataset, operators.rollout.path, or EVOLVE_HARBOR_ROLLOUT_TASKS"
            )
        if not agent:
            raise SystemExit("harbor rollout requires an agent in config or evaluator/eval.env")

        requested_budget = _positive_int(ctx.config.get("budget_tasks"), 8)
        sampling = str(ctx.config.get("task_sampling") or "head")
        seed = ctx.config.get("seed", 0)
        if not dedicated_tasks:
            split_name = str(ctx.config.get("split") or "train")
            if split_name != "train":
                raise SystemExit("harbor rollout may only consume the train split")
        setup_timeout_multiplier = _float_value(
            ctx.config.get("agent_setup_timeout_multiplier"),
            _float_value(eval_env.get("EVOLVE_HARBOR_AGENT_SETUP_TIMEOUT_MULTIPLIER"), 1),
        )
        agent_timeout_multiplier = _float_value(
            ctx.config.get("agent_timeout_multiplier"),
            _float_value(eval_env.get("EVOLVE_HARBOR_AGENT_TIMEOUT_MULTIPLIER"), 1),
        )
        verifier_timeout_multiplier = _float_value(
            ctx.config.get("verifier_timeout_multiplier"),
            _float_value(eval_env.get("EVOLVE_HARBOR_VERIFIER_TIMEOUT_MULTIPLIER"), 1),
        )
        max_retries = _configured_max_retries(ctx.config, eval_env)
        n_attempts = _positive_int(ctx.config.get("n_attempts"), 1)
        field_limit = _positive_int(ctx.config.get("field_limit"), 2000)
        pass_threshold = _float_value(ctx.config.get("pass_threshold"), 1.0)
        jobs_root = _jobs_root(ctx)

        base_command = [
            *harbor,
            "run",
            "-p",
            tasks,
            "--agent",
            agent,
            "--ae",
            f"EVOLVE_CANDIDATE_SOURCE={(checkout / 'target').resolve()}",
            "--n-attempts",
            str(n_attempts),
            "--agent-setup-timeout-multiplier",
            str(max(setup_timeout_multiplier, 1)),
            "--agent-timeout-multiplier",
            str(max(agent_timeout_multiplier, 1)),
            "--verifier-timeout-multiplier",
            str(max(verifier_timeout_multiplier, 1)),
            "--max-retries",
            str(max_retries),
            "-y",
        ]
        environment = ctx.config.get("environment")
        if environment:
            base_command.extend(["--env", str(environment)])
        environment_kwargs = ctx.config.get("environment_kwargs")
        if isinstance(environment_kwargs, dict):
            for key in sorted(environment_kwargs):
                value = environment_kwargs[key]
                base_command.extend(["--environment-kwarg", f"{key}={json.dumps(value, separators=(',', ':'))}"])
        if os.environ.get("EVOLVE_LIVE_OUTPUT") != "1":
            base_command.append("-q")
        base_command.extend(["--ae", f"EVOLVE_CANDIDATE_SOURCE={(checkout / 'target').resolve()}"])
        configured_cache = eval_env.get("EVOLVE_UV_CACHE_DIR") or os.environ.get("EVOLVE_UV_CACHE_DIR")
        uv_cache = (
            Path(configured_cache).expanduser() if configured_cache else ctx.workspace / "runs" / "runtime" / "uv-cache"
        )
        runtime = candidate_runtime_config(checkout, {})
        mount_env = dict(os.environ)
        if runtime:
            mount_env.setdefault("EVOLVE_UV_PYTHON_INSTALL_DIR", str(ctx.workspace / "runs/runtime/uv-python"))
        mounts = resolve_mounts(mount_env, uv_cache)
        write_mount_plan(ctx.run_dir, mounts)
        for overlay in write_compose_plan(ctx.run_dir, os.environ):
            base_command.extend(["--extra-docker-compose", overlay])
        base_command.extend(
            [
                "--mounts",
                json.dumps(mounts),
            ]
        )
        _append_agent_env(base_command, checkout, ctx.config)
        collect_drafts = bool(ctx.config.get("collect_skill_drafts"))
        if collect_drafts:
            base_command.extend(["--ae", f"EVOLVE_SKILL_DRAFTS_DIR={SKILL_DRAFTS_CONTAINER_DIR}"])
        base_command.extend(["--ae", "UV_CACHE_DIR=/opt/evolve/uv/cache"])
        if mount_env.get("EVOLVE_UV_PYTHON_INSTALL_DIR"):
            base_command.extend(["--ae", "UV_PYTHON_INSTALL_DIR=/installed-agent/uv-python"])
        if runtime:
            base_command.extend(["--ae", f"UV_PYTHON={runtime.python}"])
        model = ctx.config.get("model") or eval_env.get("EVOLVE_HARBOR_MODEL") or os.environ.get("EVOLVE_HARBOR_MODEL")
        if not model and os.environ.get("OPENAI_MODEL"):
            model = f"openai/{os.environ['OPENAI_MODEL']}"
        if model:
            base_command.extend(["--model", str(model)])
        include_task = ctx.config.get("include_task_name")

        skip_perfect_enabled = (
            not dedicated_tasks
            and ctx.config.get("task_names") is None
            and ctx.config.get("skip_perfect_score") is True
        )
        perfect_score = _float_value(ctx.config.get("perfect_score"), 1.0)
        max_attempts = 1 + _nonnegative_int(ctx.config.get("max_perfect_resamples"), 3) if skip_perfect_enabled else 1
        stop_limits = {
            name: ctx.config[key]
            for name, key in (("errors", "stop_after_errors"), ("failures", "stop_after_failures"))
            if key in ctx.config
        }
        tasks_dir = Path(tasks) if Path(tasks).is_dir() else None
        resample_history: list[dict[str, Any]] = []
        budget_tasks = requested_budget
        split_task_names: list[str] = []
        jobs_dir = jobs_root / f"gen-{ctx.genid}"
        returncode = 0
        cases: list[dict[str, Any]] = []
        final_is_perfect = False

        for attempt in range(max_attempts):
            batch_index: int | None = None
            split_task_names = []
            budget_tasks = requested_budget
            if not dedicated_tasks:
                if sampling == "epoch_shuffle" and ctx.config.get("task_names") is None:
                    batch_index = _resolve_epoch_batch_index(jobs_root, ctx.genid, attempt)
                sampling_key = f"{seed}:{ctx.genid}" if attempt == 0 else f"{seed}:{ctx.genid}:resample:{attempt}"
                try:
                    split_task_names = _select_train_tasks(
                        manifest_path,
                        tasks,
                        requested_budget,
                        ctx.config.get("task_names"),
                        sampling=sampling,
                        sampling_key=sampling_key,
                        seed=seed,
                        batch_index=batch_index,
                    )
                except Exception as exc:
                    raise SystemExit(str(exc)) from exc
                budget_tasks = len(split_task_names)

            default_concurrent = _positive_int(eval_env.get("EVOLVE_HARBOR_N_CONCURRENT"), budget_tasks)
            # Harbor schedules individual attempts. A single task can have multiple independent trials.
            n_concurrent = min(
                budget_tasks * n_attempts, _positive_int(ctx.config.get("n_concurrent"), default_concurrent)
            )
            jobs_dir = jobs_root / (f"gen-{ctx.genid}" if attempt == 0 else f"gen-{ctx.genid}-resample-{attempt}")
            _reset_directory(jobs_dir)

            initial_command = _batch_command(
                base_command,
                jobs_dir=jobs_dir,
                n_concurrent=n_concurrent,
                budget_tasks=budget_tasks,
                task_selectors=split_task_names,
                include_task=include_task,
            )
            run_options = {"jobs_dir": jobs_dir, "stop_limits": stop_limits} if stop_limits else {}
            attempt_log = rollout_dir / ("harbor.log" if attempt == 0 else f"harbor-resample-{attempt}.log")
            returncode = _run_harbor(initial_command, checkout, attempt_log, harbor_env, **run_options)
            if attempt > 0 and attempt_log.is_file():
                (rollout_dir / "harbor.log").write_text(
                    attempt_log.read_text(encoding="utf-8", errors="replace"), encoding="utf-8"
                )
            cases = _with_missing_result_placeholders(
                collect_cases(
                    jobs_dir,
                    field_limit=field_limit,
                    pass_threshold=pass_threshold,
                    tasks_dir=tasks_dir,
                    workspace=ctx.workspace,
                    trajectory_archive_dir=rollout_dir / "trajectories",
                ),
                split_task_names,
            )
            if not cases:
                cases = [_batch_failure_case(attempt_log, returncode, field_limit)]

            _write_json(rollout_dir / "cases.json", cases)
            _write_json(
                rollout_dir / "harbor-state.json",
                build_harbor_state(
                    cases,
                    jobs_dir=jobs_dir,
                    tasks_dir=tasks_dir,
                    workspace=ctx.workspace,
                    generation=str(ctx.genid),
                    role="dedicated" if dedicated_tasks else "train",
                    harbor_returncode=returncode,
                ),
            )
            require_rollout_cases(cases, returncode=returncode, harbor_log=attempt_log)

            final_is_perfect = _is_perfect_batch(cases, budget_tasks * n_attempts, perfect_score)
            if skip_perfect_enabled:
                resample_history.append(
                    {
                        "attempt": attempt,
                        "batch_index": batch_index,
                        "task_names": list(split_task_names),
                        "jobs_dir": str(jobs_dir),
                        "tasks_observed": len(cases),
                        "passed": sum(case.get("outcome") == "passed" for case in cases),
                        "all_perfect": final_is_perfect,
                    }
                )
            if not skip_perfect_enabled or not final_is_perfect:
                break

        if skip_perfect_enabled:
            _write_json(rollout_dir / "resamples.json", resample_history)
        collected_drafts: list[dict[str, Any]] = []
        if collect_drafts:
            collected_drafts = _collect_skill_drafts(jobs_dir, rollout_dir / "skill-drafts")
            _write_json(rollout_dir / "skill-drafts.json", collected_drafts)

        rewards = [case["reward"] for case in cases if isinstance(case.get("reward"), (int, float))]
        counts = {name: sum(case["outcome"] == name for case in cases) for name in _OUTCOME_ORDER}
        summary = {
            "variant": "harbor",
            "split": "dedicated" if dedicated_tasks else "train",
            "harbor_returncode": returncode,
            "tasks_requested": budget_tasks,
            "tasks_observed": len(cases),
            "passed": counts["passed"],
            "failed": counts["failed"],
            **execution_error_summary(cases),
            **summarize_time_budgets(cases),
            "mean_observed_reward": round(sum(rewards) / len(rewards), 6) if rewards else None,
            "jobs_dir": str(jobs_dir),
        }
        if skip_perfect_enabled:
            summary["all_perfect"] = final_is_perfect
            summary["skip_mutation"] = final_is_perfect
            summary["resample_attempts"] = max(0, len(resample_history) - 1)
            summary["perfect_score"] = perfect_score
        if collect_drafts:
            summary["skill_drafts_collected"] = len(collected_drafts)
        return RolloutResult(
            summary=summary,
            artifacts=[
                "rollout/harbor.log",
                "rollout/cases.json",
                "rollout/harbor-state.json",
                *(["rollout/resamples.json"] if skip_perfect_enabled else []),
                *(["rollout/skill-drafts.json"] if collect_drafts else []),
                f"harbor-jobs:{jobs_dir}",
            ],
        )
