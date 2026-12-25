"""Run official-style per-task debugger analysis for Agentic Harness Engineering."""

from __future__ import annotations

import concurrent.futures
import hashlib
import json
import math
import re
from collections import Counter
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from evolve.agent import AgentCommandError
from evolve.archive import archive_path, merged_rows
from evolve.config import operator_blocks, operator_runtime_config
from evolve.frozen import sdk
from evolve.frozen.config import Config, boolean, integer, number, string
from evolve.frozen.config import object as object_field
from evolve.frozen.interfaces import AnalyzeOperator, AnalyzeResult, OperatorContext
from evolve.integrations.harbor._agent_roles import uses_miniswe_meta_submission
from library._shared.runners import run_readonly_agent


def _positive_timeout(config: dict[str, object]) -> None:
    for key in ("timeout_per_task", "synthesis_timeout_s"):
        timeout = config.get(key)
        if timeout is not None and float(timeout) <= 0:
            raise ValueError(f"{key} must be positive")


CONFIG = Config(
    {
        "max_tasks": integer(default=90, minimum=1),
        "max_concurrent": integer(default=16, minimum=1),
        "timeout_per_task": number(),
        "retry_attempts": integer(default=1, minimum=1),
        "debugger": object_field(additional_properties=True),
        "debugger_max_retries": integer(minimum=0),
        "debugger_agent_kwargs": object_field(additional_properties=True),
        "field_limit": integer(default=2000, minimum=1),
        "pass_threshold": number(default=1.0),
        "history_source": string(
            choices=("archive", "rollouts", "auto"),
            description="Source for Best Ever and Task Stability ('archive', 'rollouts' for train-only isolation, or 'auto').",
        ),
        "synthesize_overview": boolean(
            description="Run one read-only cross-task LLM synthesis pass to cluster root causes into overview.md.",
        ),
        "synthesis_timeout_s": number(
            description="Timeout in seconds for the optional cross-task LLM synthesis step.",
        ),
        "agent": string(),
        "agent_kwargs": object_field(additional_properties=True),
        "model": string(),
    },
    refine=_positive_timeout,
)


Case = dict[str, Any]
INFRA_OUTCOMES = {"infra_error", "incomplete"}
ARTIFACTS = [
    "analyze/feedback.md",
    "analyze/analysis/overview.md",
    "analyze/analysis/change_evaluation.json",
    "analyze/analysis/history_analysis.json",
    "analyze/evidence/selected.md",
    "analyze/evidence/overview.json",
    "analyze/evidence/cases.jsonl",
]
SYNTHESIS_EVIDENCE_PATH = "/app/task/inputs/synthesis-input.json"
SYNTHESIS_RESPONSE_FILE = "ahe-debugger-response.md"
COLLECTION_LIMIT = 32
MAX_NESTING = 6
EXPANSION_FACTOR = 8
TRUNCATION_KEY = "__ahe_truncated__"
DEBUGGER_EVIDENCE_PATH = "/app/task/inputs/trace-evidence.json"
_SECRET_NAME = r"[a-z0-9_-]*(?:api[_-]?key|access[_-]?token|auth(?:orization)?|secret|password)"
_SECRET_DOUBLE_QUOTED = re.compile(rf'(?i)\b({_SECRET_NAME})\b(["\']?)(\s*[:=]\s*)"(?:\\.|[^"\\\r\n])*"')
_SECRET_SINGLE_QUOTED = re.compile(rf"(?i)\b({_SECRET_NAME})\b([\"']?)(\s*[:=]\s*)'(?:\\.|[^'\\\r\n])*'")
_BASIC_AUTHORIZATION = re.compile(rf"(?i)\b({_SECRET_NAME})\b([\"']?)(\s*[:=]\s*)(Basic)(\s+)([^\s,;}}]+)")
_SECRET_ASSIGNMENT = re.compile(
    rf"(?i)\b({_SECRET_NAME})\b([\"']?)(\s*[:=]\s*)"
    r"(?![\"'])(?!(?:Basic|Bearer)(?:\s|$))(?!\[REDACTED\])([^\s,;}]+)"
)
_BEARER = re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]+")
_SECRET_KEY = re.compile(r"(?i)(?:api[_-]?key|access[_-]?token|auth(?:orization)?|secret|password)")


def _write_json(path: Path, payload: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n")


def _write_jsonl(path: Path, rows: list[Case]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(row, sort_keys=True) + "\n" for row in rows))


def _positive_int(value: object, default: int) -> int:
    try:
        return max(1, int(value))
    except (TypeError, ValueError):
        return default


def _nonnegative_int(value: object, default: int) -> int:
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return default


def _pass_threshold(value: object) -> float:
    if isinstance(value, bool):
        raise ValueError("AHE pass_threshold must be a finite number")
    try:
        threshold = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError("AHE pass_threshold must be a finite number") from exc
    if not math.isfinite(threshold):
        raise ValueError("AHE pass_threshold must be a finite number")
    return threshold


def _redact(text: str) -> str:
    text = _BEARER.sub("Bearer [REDACTED]", text)
    text = _SECRET_DOUBLE_QUOTED.sub(r'\1\2\3"[REDACTED]"', text)
    text = _SECRET_SINGLE_QUOTED.sub(r"\1\2\3'[REDACTED]'", text)
    text = _BASIC_AUTHORIZATION.sub(r"\1\2\3\4\5[REDACTED]", text)
    return _SECRET_ASSIGNMENT.sub(
        lambda match: f"{match.group(1)}{match.group(2)}{match.group(3)}[REDACTED]",
        text,
    )


def _clip(value: object, limit: int) -> str:
    if isinstance(value, str):
        text = value
    else:
        try:
            text = json.dumps(value, sort_keys=True)
        except (TypeError, ValueError):
            text = str(value)
    text = _redact(text.strip())
    if len(text) <= limit:
        return text
    marker = "...[truncated]"
    if limit <= len(marker):
        return marker[:limit]
    return text[: limit - len(marker)] + marker


def _truncation(reason: str) -> dict[str, str]:
    return {TRUNCATION_KEY: reason}


def _bounded(
    value: object,
    limit: int,
    *,
    depth: int = 0,
    remaining: list[int] | None = None,
) -> object:
    if remaining is None:
        remaining = [COLLECTION_LIMIT * EXPANSION_FACTOR]
    if isinstance(value, str):
        return _clip(value, limit)
    if isinstance(value, list):
        if depth >= MAX_NESTING:
            return _truncation("depth")
        result = []
        reason = None
        for index, item in enumerate(value):
            if index >= COLLECTION_LIMIT:
                reason = "width"
                break
            if remaining[0] <= 0:
                reason = "expansion"
                break
            remaining[0] -= 1
            result.append(_bounded(item, limit, depth=depth + 1, remaining=remaining))
        if reason:
            result.append(_truncation(reason))
        return result
    if isinstance(value, dict):
        if depth >= MAX_NESTING:
            return _truncation("depth")
        result = {}
        reason = None
        for index, (key, item) in enumerate(value.items()):
            if index >= COLLECTION_LIMIT:
                reason = "width"
                break
            if remaining[0] <= 0:
                reason = "expansion"
                break
            remaining[0] -= 1
            clipped_key = _clip(key, limit)
            result[clipped_key] = (
                "[REDACTED]"
                if _SECRET_KEY.search(str(key))
                else _bounded(item, limit, depth=depth + 1, remaining=remaining)
            )
        if reason:
            marker = TRUNCATION_KEY
            while marker in result:
                marker += "_"
            result[marker] = reason
        return result
    return value if isinstance(value, (int, float, bool)) or value is None else _clip(value, limit)


def _list(value: object) -> list[Any]:
    return value if isinstance(value, list) else []


def _dict(value: object) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _load_cases(path: Path) -> tuple[list[Case], str | None]:
    if not path.is_file():
        return [], f"missing rollout cases: {path}"
    try:
        payload = json.loads(path.read_text())
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        return [], f"unreadable rollout cases: {exc}"
    if not isinstance(payload, list):
        return [], "rollout cases must be a JSON list"
    return [case for case in payload if isinstance(case, dict)], None


def _normalize(case: Case, field_limit: int) -> Case:
    all_messages = [_clip(item, field_limit) for item in _list(case.get("agent_messages")) if isinstance(item, str)]
    tool_calls = [
        {
            "name": _clip(call.get("name") or "unknown", field_limit),
            "arguments": _clip(call.get("arguments") or "", field_limit),
        }
        for call in _list(case.get("tool_calls"))
        if isinstance(call, dict)
    ]
    observations = [_clip(item, field_limit) for item in _list(case.get("observations"))]
    events = [event for event in _list(case.get("events")) if isinstance(event, dict)]
    raw_output = case.get("raw_agent_output")
    final_response = all_messages[-1] if all_messages else _clip(raw_output, field_limit) if raw_output else ""
    reward = case.get("reward")
    return {
        "trial_name": _clip(case.get("trial_name") or "", field_limit),
        "task_name": _clip(case.get("task_name") or "", field_limit),
        "outcome": _clip(case.get("outcome") or "unknown", field_limit),
        "reward": (
            reward
            if isinstance(reward, (int, float)) and not isinstance(reward, bool) and math.isfinite(float(reward))
            else None
        ),
        "instruction": _clip(case.get("instruction") or "", field_limit),
        "agent_messages": _bounded(all_messages, field_limit),
        "tool_calls": _bounded(tool_calls, field_limit),
        "observations": _bounded(observations, field_limit),
        "events": _bounded(events, field_limit),
        "final_response": final_response,
        "verifier_output": _clip(case.get("verifier_output") or "", field_limit),
        "verifier_rewards": _bounded(_dict(case.get("verifier_rewards")), field_limit),
        "exception": _bounded(_dict(case.get("exception")), field_limit),
        "usage": _bounded(_dict(case.get("usage")), field_limit),
        "timing_s": _bounded(_dict(case.get("timing_s")), field_limit),
    }


@dataclass(frozen=True)
class TaskAnalysisJob:
    task_name: str
    cases: tuple[Case, ...]
    n_pass: int
    n_fail: int
    n_timeout: int
    mode: str


@dataclass(frozen=True)
class DebuggerResult:
    job: TaskAnalysisJob
    response: str
    usage: dict[str, Any]
    error: str | None = None


def _case_outcome(case: Case, pass_threshold: float) -> str:
    outcome = str(case.get("outcome") or "unknown")
    if outcome in INFRA_OUTCOMES:
        return "infra"
    reward = case.get("reward")
    if isinstance(reward, (int, float)) and not isinstance(reward, bool) and math.isfinite(float(reward)):
        return "passed" if float(reward) >= pass_threshold else "failed"
    return outcome


def _build_jobs(cases: list[Case], max_tasks: int, pass_threshold: float = 1.0) -> list[TaskAnalysisJob]:
    grouped: dict[str, list[Case]] = {}
    for case in cases:
        task_name = str(case.get("task_name") or case.get("trial_name") or "unknown")
        grouped.setdefault(task_name, []).append(case)
    jobs = []
    for task_name, task_cases in grouped.items():
        comparable_cases = []
        for case in task_cases:
            outcome = _case_outcome(case, pass_threshold)
            if outcome == "infra":
                continue
            comparable_cases.append({**case, "outcome": outcome})
        if not comparable_cases:
            continue
        n_pass = sum(case.get("outcome") == "passed" for case in comparable_cases)
        n_timeout = sum(case.get("outcome") == "timeout" for case in comparable_cases)
        n_fail = len(comparable_cases) - n_pass - n_timeout
        jobs.append(
            TaskAnalysisJob(
                task_name=task_name,
                cases=tuple(comparable_cases),
                n_pass=n_pass,
                n_fail=n_fail,
                n_timeout=n_timeout,
                mode="debug" if n_fail or n_timeout else "summary",
            )
        )
    jobs.sort(key=lambda job: (job.mode == "summary", -(job.n_fail + job.n_timeout), job.task_name))
    return jobs[:max_tasks]


_DEBUG_K1 = """You are the AHE LLM debugger. Analyze this failed or timed-out rollout for {task_name}.
Return under 300 words using exactly these headings:
FAILURE POINT:
ROOT CAUSE:
WHAT SHOULD HAVE BEEN DONE:
GENERAL LESSON:
Ground every claim in the trace and identify a harness-level mechanism."""

_DEBUG_KN = """You are the AHE LLM debugger. Compare all {n_total} rollouts for {task_name} ({trace_labels}).
Return under 300 words using exactly these headings:
PASS vs FAIL:
FAILURE POINT:
ROOT CAUSE:
WHAT SHOULD HAVE BEEN DONE:
GENERAL LESSON:
Explain which harness behavior separates passing and failing traces."""

_SUMMARY_K1 = """You are the AHE LLM debugger. Summarize this successful rollout for {task_name}.
Return under 150 words using exactly these headings:
KEY STRATEGY:
SUCCESS FACTORS:
REUSABLE PATTERN:
FRAGILITY RISK:"""

_SUMMARY_KN = """You are the AHE LLM debugger. Compare all {n_total} successful rollouts for {task_name}.
Return under 150 words using exactly these headings:
KEY STRATEGY:
SUCCESS FACTORS:
REUSABLE PATTERN:
FRAGILITY RISK:
Identify the common harness behavior across traces."""


def _trace_labels(job: TaskAnalysisJob) -> str:
    return ", ".join(
        f"trace{index:02d}="
        + (
            "PASS"
            if case.get("outcome") == "passed"
            else "TIMEOUT"
            if case.get("outcome") in {"timeout", "incomplete"}
            else "FAIL"
        )
        for index, case in enumerate(job.cases, start=1)
    )


def _debugger_evidence(job: TaskAnalysisJob) -> str:
    return (
        json.dumps(
            {
                "task_name": job.task_name,
                "trace_labels": _trace_labels(job),
                "traces": list(job.cases),
            },
            indent=2,
            sort_keys=True,
        )
        + "\n"
    )


def _debugger_prompt(job: TaskAnalysisJob) -> str:
    if job.mode == "debug":
        template = _DEBUG_K1 if len(job.cases) == 1 else _DEBUG_KN
    else:
        template = _SUMMARY_K1 if len(job.cases) == 1 else _SUMMARY_KN
    return (
        template.format(
            task_name=job.task_name,
            n_total=len(job.cases),
            trace_labels=_trace_labels(job),
        )
        + "\n\n# Trace evidence\n\n"
        + f"Read the complete bounded trace evidence from `{DEBUGGER_EVIDENCE_PATH}` before writing the report."
    )


def _debugger_runner_prompt(job: TaskAnalysisJob, config: dict[str, Any]) -> str:
    prompt = _debugger_prompt(job)
    if not uses_miniswe_meta_submission(config):
        return prompt
    return (
        prompt + "\n\n# MiniSWE submission protocol\n\n"
        "Every response must include a Bash tool call. Use Bash to inspect the mounted evidence as needed. "
        "Write the complete requested report to `/logs/artifacts/ahe-debugger-response.md`, then finish with a "
        "standalone Bash tool call that executes `echo COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT`. Do not modify the "
        "experiment workspace."
    )


_DEBUGGER_RUNNER_KEYS = (
    "runner",
    "agent",
    "model",
    "environment",
    "image",
    "agent_kwargs",
    "agent_env",
    "agent_pythonpath",
    "use_evolved_agent",
)


def _debugger_runner_config(checkout: Path, analyzer_config: dict[str, Any]) -> dict[str, Any]:
    debugger = analyzer_config.get("debugger")
    if debugger is not None and not isinstance(debugger, dict):
        raise RuntimeError("AHE debugger configuration must be a mapping")
    source = debugger
    if source is None:
        try:
            source = operator_runtime_config(operator_blocks(checkout), "mutate")
        except ValueError as exc:
            raise RuntimeError(
                "AHE debugger requires analyze.debugger configuration (or operators.mutate.config configuration)"
            ) from exc
    config = {key: source[key] for key in _DEBUGGER_RUNNER_KEYS if key in source}
    debugger_agent_kwargs = analyzer_config.get("debugger_agent_kwargs")
    if debugger_agent_kwargs is not None:
        if not isinstance(debugger_agent_kwargs, dict):
            raise RuntimeError("AHE debugger_agent_kwargs must be a mapping")
        inherited_agent_kwargs = config.get("agent_kwargs")
        if inherited_agent_kwargs is not None and not isinstance(inherited_agent_kwargs, dict):
            raise RuntimeError("AHE debugger agent_kwargs must be a mapping")
        config["agent_kwargs"] = {
            **(inherited_agent_kwargs or {}),
            **debugger_agent_kwargs,
        }
    config["max_retries"] = 0
    if not config.get("agent") or not config.get("model"):
        raise RuntimeError("AHE debugger requires agent and model")
    return config


def _safe_task_name(task_name: str) -> str:
    if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,199}", task_name):
        return task_name
    return "task-" + hashlib.sha256(task_name.encode()).hexdigest()


def _run_debugger_job(checkout: Path, ctx: OperatorContext, job: TaskAnalysisJob) -> DebuggerResult:
    debugger = ctx.config.get("debugger")
    nested = debugger if isinstance(debugger, dict) else {}
    max_retries = _nonnegative_int(
        ctx.config.get("debugger_max_retries", nested.get("max_retries")),
        0,
    )
    attempts = max_retries + 1
    timeout_s = float(ctx.config.get("timeout_per_task") or nested.get("timeout_s") or 600)
    runner_config = _debugger_runner_config(checkout, ctx.config)
    runner_ctx = replace(ctx, config=runner_config)
    slug = _safe_task_name(job.task_name)
    last_error: AgentCommandError | None = None
    for attempt in range(1, attempts + 1):
        try:
            result = run_readonly_agent(
                checkout,
                _debugger_runner_prompt(job, runner_config),
                runner_ctx,
                output_dir=ctx.run_dir / "analyze" / "debugger" / slug / f"attempt-{attempt}",
                job_name=f"ahe-debug-{slug}-attempt-{attempt}",
                timeout_s=timeout_s,
                input_files={"trace-evidence.json": _debugger_evidence(job)},
            )
            return DebuggerResult(job, result.output.strip(), dict(result.usage))
        except AgentCommandError as exc:
            last_error = exc
    assert last_error is not None
    raise last_error


def _run_debugger_job_safe(checkout: Path, ctx: OperatorContext, job: TaskAnalysisJob) -> DebuggerResult:
    try:
        return _run_debugger_job(checkout, ctx, job)
    except AgentCommandError as exc:
        error = _clip(str(exc), 500)
        response = (
            f"ANALYSIS UNAVAILABLE: The debugger failed after its configured attempts: {error}\n\n"
            f"TRACE EVIDENCE: All {len(job.cases)} bounded trace(s) remain available in the task detail and "
            "evidence files.\n\n"
            "NEXT ACTION: Do not infer a harness change from this missing analysis; inspect the preserved traces "
            "or rely on the other completed task reports."
        )
        return DebuggerResult(job, response, dict(exc.usage), error=error)


def _run_debugger_jobs(checkout: Path, ctx: OperatorContext, jobs: list[TaskAnalysisJob]) -> list[DebuggerResult]:
    if not jobs:
        return []
    completed = [_run_debugger_job_safe(checkout, ctx, jobs[0])]
    workers = _positive_int(ctx.config.get("max_concurrent"), 16)
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [pool.submit(_run_debugger_job_safe, checkout, ctx, job) for job in jobs[1:]]
        completed.extend(future.result() for future in concurrent.futures.as_completed(futures))
    by_task = {result.job.task_name: result for result in completed}
    return [by_task[job.task_name] for job in jobs]


def _outcome_counts(cases: list[Case]) -> dict[str, int]:
    counts = Counter(str(case.get("outcome") or "unknown") for case in cases)
    items = [(name, count) for name, count in sorted(counts.items()) if name != TRUNCATION_KEY]
    if len(counts) <= COLLECTION_LIMIT and len(items) == len(counts):
        return dict(items)
    kept = dict(items[: COLLECTION_LIMIT - 1])
    kept[TRUNCATION_KEY] = len(counts) - len(kept)
    return kept


def _overview(cases: list[Case], jobs: list[TaskAnalysisJob], error: str | None) -> Case:
    rewards = [
        float(case["reward"])
        for case in cases
        if isinstance(case.get("reward"), (int, float)) and not isinstance(case.get("reward"), bool)
    ]
    return {
        "status": "error" if error else "ok",
        "error": error,
        "observed": len(cases),
        "selected": sum(len(job.cases) for job in jobs),
        "tasks": len(jobs),
        "outcomes": _outcome_counts(cases),
        "mean_reward": round(sum(rewards) / len(rewards), 6) if rewards else None,
        "cases": [
            {
                "trial_name": case.get("trial_name"),
                "task_name": case.get("task_name"),
                "outcome": case.get("outcome"),
                "reward": case.get("reward"),
            }
            for job in jobs
            for case in job.cases
        ],
    }


def _task_outcomes(cases: list[Case], pass_threshold: float) -> dict[str, str]:
    task_names = {str(case.get("task_name") or case.get("trial_name") or "unknown") for case in cases}
    jobs = _build_jobs(cases, max(1, len(cases)), pass_threshold)
    outcomes = {
        job.task_name: "fail" if job.n_fail or job.n_timeout else "pass" if job.n_pass else "unknown" for job in jobs
    }
    return {task_name: outcomes.get(task_name, "unknown") for task_name in sorted(task_names)}


def _transition(before: str | None, after: str | None) -> str:
    if before == "fail" and after == "pass":
        return "fail_to_pass"
    if before == "pass" and after == "fail":
        return "pass_to_fail"
    if before == after == "pass":
        return "unchanged_pass"
    if before == after == "fail":
        return "unchanged_fail"
    return "unknown"


def _change_verdict(predicted: list[str], fixed: list[str], realized: list[str]) -> str:
    if realized and not fixed:
        return "HARMFUL"
    if realized and fixed:
        return "MIXED"
    if predicted and len(fixed) == len(predicted):
        return "EFFECTIVE"
    if fixed:
        return "PARTIALLY_EFFECTIVE"
    return "INEFFECTIVE"


def _canonical_task_reference(task: object, observed_tasks: set[str]) -> str:
    reference = str(task)
    if reference in observed_tasks:
        return reference
    matches = []
    for observed in observed_tasks:
        leaf = observed.rsplit("/", 1)[-1]
        aliases = {leaf, leaf.rsplit("__", 1)[-1]}
        if reference in aliases:
            matches.append(observed)
    return matches[0] if len(matches) == 1 else reference


def _generation_number(genid: object) -> int | None:
    match = re.match(r"(\d+)", str(genid or "").strip())
    return int(match.group(1)) if match else None


def _read_json_dict(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    return payload if isinstance(payload, dict) else None


def _change_evaluation(
    ctx: OperatorContext,
    cases: list[Case],
    field_limit: int,
    pass_threshold: float,
    *,
    history_analysis: Case | None = None,
) -> Case:
    best_ever = history_analysis.get("best_ever") if isinstance(history_analysis, dict) else None
    if ctx.parent in (None, "0"):
        after = _task_outcomes(cases, pass_threshold)
        comparable = sum(v in {"pass", "fail"} for v in after.values())
        parent_score = round(sum(v == "pass" for v in after.values()) / comparable, 6) if comparable else None
        return {
            "status": "baseline",
            "manifest": None,
            "transitions": {},
            "net_transitions": {"fail_to_pass": 0, "pass_to_fail": 0, "net_delta": 0},
            "has_harmful_change": False,
            "after_auto_rollback": False,
            "baseline_genid": None,
            "baseline_rollout_genid": None,
            "baseline_score": None,
            "parent_score": parent_score,
            "score_delta": None,
            "best_ever": best_ever,
            "prediction_results": {},
            "risk_results": {},
            "change_evaluations": [],
            "unattributed_regressions": [],
            "summary": "baseline generation",
        }
    prior_run = ctx.workspace / "runs" / f"gen-{ctx.parent}"
    prior_rollback = _read_json_dict(prior_run / "mutate" / "rollback.json")
    after_auto_rollback = False
    baseline_genid: str | None = None
    baseline_rollout_genid = str(ctx.parent)
    baseline_cases_path = prior_run / "rollout" / "cases.json"
    if (
        isinstance(prior_rollback, dict)
        and prior_rollback.get("rolled_back") is True
        and prior_rollback.get("base_rollout_genid")
    ):
        candidate_base_genid = str(prior_rollback["base_rollout_genid"])
        candidate_base_path = ctx.workspace / "runs" / f"gen-{candidate_base_genid}" / "rollout" / "cases.json"
        if candidate_base_path.is_file():
            baseline_cases_path = candidate_base_path
            baseline_rollout_genid = candidate_base_genid
            baseline_genid = str(prior_rollback.get("to_base") or "") or None
            after_auto_rollback = True
    if baseline_genid is None:
        prior_parents = _read_json_dict(prior_run / "select" / "parents.json")
        if (
            isinstance(prior_parents, dict)
            and isinstance(prior_parents.get("parents"), list)
            and prior_parents["parents"]
        ):
            baseline_genid = str(prior_parents["parents"][0])

    prior_raw, error = _load_cases(baseline_cases_path)
    if error:
        raise RuntimeError(error)
    manifest_path = prior_run / "mutate" / "change_manifest.json"
    try:
        candidate_manifest = json.loads(manifest_path.read_text())
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        candidate_manifest = None
    manifest = (
        candidate_manifest
        if isinstance(candidate_manifest, dict) and isinstance(candidate_manifest.get("changes"), list)
        else None
    )
    before = _task_outcomes([_normalize(case, field_limit) for case in prior_raw], pass_threshold)
    after = _task_outcomes(cases, pass_threshold)
    transitions = {
        task: _transition(before.get(task), after.get(task)) for task in sorted(before.keys() | after.keys())
    }
    observed_tasks = set(transitions)
    predicted = {
        _canonical_task_reference(task, observed_tasks)
        for change in (manifest["changes"] if manifest else [])
        if isinstance(change, dict)
        for task in change.get("predicted_fixes", [])
    }
    risks = {
        _canonical_task_reference(task, observed_tasks)
        for change in (manifest["changes"] if manifest else [])
        if isinstance(change, dict)
        for task in change.get("risk_tasks", [])
    }
    evaluations = []
    for change in manifest["changes"] if manifest else []:
        if not isinstance(change, dict):
            continue
        change_predicted = [
            _canonical_task_reference(task, observed_tasks) for task in change.get("predicted_fixes", [])
        ]
        change_risks = [_canonical_task_reference(task, observed_tasks) for task in change.get("risk_tasks", [])]
        fixed = [task for task in change_predicted if transitions.get(task) == "fail_to_pass"]
        still_failed = [task for task in change_predicted if task not in fixed]
        realized = [task for task in change_risks if transitions.get(task) == "pass_to_fail"]
        evaluations.append(
            {
                "change_id": str(change.get("id") or "unknown"),
                "description": str(change.get("description") or ""),
                "files": [str(path) for path in change.get("files", [])],
                "predicted_fixes": change_predicted,
                "actually_fixed": fixed,
                "still_failed": still_failed,
                "predicted_risks": change_risks,
                "risk_realized": realized,
                "verdict": _change_verdict(change_predicted, fixed, realized),
            }
        )
    unattributed = [
        task
        for task, transition in transitions.items()
        if transition == "pass_to_fail" and task not in predicted and task not in risks
    ]
    n_fail_to_pass = sum(t == "fail_to_pass" for t in transitions.values())
    n_pass_to_fail = sum(t == "pass_to_fail" for t in transitions.values())
    net_delta = n_fail_to_pass - n_pass_to_fail
    before_comp = sum(v in {"pass", "fail"} for v in before.values())
    after_comp = sum(v in {"pass", "fail"} for v in after.values())
    baseline_score = round(sum(v == "pass" for v in before.values()) / before_comp, 6) if before_comp else None
    parent_score = round(sum(v == "pass" for v in after.values()) / after_comp, 6) if after_comp else None
    score_delta = (
        round(parent_score - baseline_score, 6) if (parent_score is not None and baseline_score is not None) else None
    )
    has_harmful = any(item["verdict"] == "HARMFUL" for item in evaluations)
    summary = ", ".join(f"{item['change_id']}: {item['verdict']}" for item in evaluations)
    return {
        "status": "evaluated",
        "manifest": str(manifest_path) if manifest else None,
        "transitions": transitions,
        "net_transitions": {
            "fail_to_pass": n_fail_to_pass,
            "pass_to_fail": n_pass_to_fail,
            "net_delta": net_delta,
        },
        "has_harmful_change": has_harmful,
        "after_auto_rollback": after_auto_rollback,
        "baseline_genid": baseline_genid,
        "baseline_rollout_genid": baseline_rollout_genid,
        "baseline_score": baseline_score,
        "parent_score": parent_score,
        "score_delta": score_delta,
        "best_ever": best_ever,
        "prediction_results": {
            task: "confirmed" if transitions.get(task) == "fail_to_pass" else "not_confirmed"
            for task in sorted(predicted)
        },
        "risk_results": {
            task: "realized" if transitions.get(task) == "pass_to_fail" else "not_realized" for task in sorted(risks)
        },
        "change_evaluations": evaluations,
        "unattributed_regressions": unattributed,
        "summary": summary,
    }


def _task_vector_outcome(task: Case, pass_threshold: float) -> str:
    trials = _list(task.get("trials"))
    rewards: list[float] = []
    for trial in trials:
        if not isinstance(trial, dict):
            return "exception"
        status = str(trial.get("status") or "")
        owner = str(trial.get("owner") or "benchmark")
        scoreable = status == "benchmark_complete" or (
            status == "timeout" and owner in {"benchmark_agent", "benchmark_verifier"}
        )
        reward = trial.get("reward")
        if (
            not scoreable
            or not isinstance(reward, (int, float))
            or isinstance(reward, bool)
            or not math.isfinite(float(reward))
        ):
            return "exception"
        rewards.append(float(reward))
    if rewards and all(reward >= pass_threshold for reward in rewards):
        return "pass"
    if rewards:
        return "fail"
    return "exception"


def _compute_stability(histories: dict[str, list[str]]) -> dict[str, list[str]]:
    stability: dict[str, list[str]] = {
        "stable_pass": [],
        "stable_fail": [],
        "unstable": [],
        "possibly_unstable": [],
        "infra_only": [],
    }
    for task_name, outcomes in histories.items():
        verifier_outcomes = [outcome for outcome in outcomes if outcome in {"pass", "fail"}]
        if not verifier_outcomes:
            stability["infra_only"].append(task_name)
        elif "pass" in verifier_outcomes and "fail" in verifier_outcomes:
            key = "unstable" if len(verifier_outcomes) >= 3 else "possibly_unstable"
            stability[key].append(task_name)
        elif "pass" in verifier_outcomes:
            stability["stable_pass"].append(task_name)
        else:
            stability["stable_fail"].append(task_name)
    for tasks in stability.values():
        tasks.sort()
    return stability


def _archive_analysis(ctx: OperatorContext) -> Case:
    pass_threshold = _pass_threshold(ctx.config.get("pass_threshold", 1.0))
    rows = [
        row
        for row in merged_rows(archive_path(ctx.workspace))
        if row.get("selection_eligible") is True and isinstance(row.get("task_vector"), dict)
    ]
    scored = [
        row for row in rows if isinstance(row.get("score"), (int, float)) and not isinstance(row.get("score"), bool)
    ]
    best = max(scored, key=lambda row: float(row["score"]), default=None)
    histories: dict[str, list[str]] = {}
    for row in rows:
        tasks = _dict(_dict(row.get("task_vector")).get("tasks"))
        for task_name, task in tasks.items():
            if isinstance(task, dict):
                histories.setdefault(str(task_name), []).append(_task_vector_outcome(task, pass_threshold))

    return {
        "source": "archive",
        "best_ever": ({"genid": str(best["genid"]), "score": float(best["score"])} if best is not None else None),
        "stability": _compute_stability(histories),
    }


def _has_private_gate_split(checkout: Path, workspace: Path) -> bool:
    for root in (checkout, workspace):
        manifest = _read_json_dict(root / "evaluator" / "splits.json")
        if not isinstance(manifest, dict):
            continue
        tasks = manifest.get("tasks")
        if isinstance(tasks, dict) and isinstance(tasks.get("gate"), list) and len(tasks["gate"]) > 0:
            return True
    return False


def _rollout_parent_lookup(workspace: Path) -> dict[str, str]:
    """Map rollout genid -> evaluated parent genid without reading any Gate scores or task vectors."""
    mapping: dict[str, str] = {}
    arch = archive_path(workspace)
    if arch.is_file():
        for row in merged_rows(arch):
            genid = str(row.get("genid") or "").strip()
            parent = row.get("parent")
            if genid and parent is not None and str(parent).strip():
                mapping[genid] = str(parent).strip()
    runs_dir = workspace / "runs"
    if runs_dir.is_dir():
        for parents_file in sorted(runs_dir.glob("gen-*/select/parents.json")):
            gen_name = parents_file.parent.parent.name
            if not gen_name.startswith("gen-"):
                continue
            run_genid = gen_name[4:]
            payload = _read_json_dict(parents_file)
            if isinstance(payload, dict) and isinstance(payload.get("parents"), list) and payload["parents"]:
                mapping.setdefault(run_genid, str(payload["parents"][0]))
    return mapping


def _rollout_history_analysis(
    ctx: OperatorContext,
    current_cases: list[Case],
    field_limit: int,
    pass_threshold: float,
) -> Case:
    """Build Best Ever and Task Stability exclusively from historical Train rollouts (zero Gate leakage)."""
    current_gen_num = _generation_number(ctx.genid)
    parent_by_run = _rollout_parent_lookup(ctx.workspace)
    parent_by_run[str(ctx.genid)] = str(ctx.parent or "0")

    entries: list[tuple[int, str, str, list[Case]]] = []
    runs_dir = ctx.workspace / "runs"
    seen_current = False
    if runs_dir.is_dir():
        for cases_path in sorted(runs_dir.glob("gen-*/rollout/cases.json")):
            gen_name = cases_path.parent.parent.name
            if not gen_name.startswith("gen-"):
                continue
            run_genid = gen_name[4:]
            gen_num = _generation_number(run_genid)
            if gen_num is None:
                continue
            if current_gen_num is not None and gen_num > current_gen_num:
                continue
            if run_genid == str(ctx.genid):
                seen_current = True
                norm_cases = current_cases
            else:
                raw_cases, err = _load_cases(cases_path)
                if err or not raw_cases:
                    continue
                norm_cases = [_normalize(case, field_limit) for case in raw_cases]
            evaluated_genid = parent_by_run.get(run_genid) or str(max(0, gen_num - 1))
            entries.append((gen_num, run_genid, evaluated_genid, norm_cases))
    if not seen_current:
        entries.append((current_gen_num or 0, str(ctx.genid), str(ctx.parent or "0"), current_cases))
    entries.sort(key=lambda item: (item[0], item[1]))

    histories: dict[str, list[str]] = {}
    generations: list[dict[str, Any]] = []
    current_parent_entry: dict[str, Any] | None = None

    for gen_num, run_genid, evaluated_genid, norm_cases in entries:
        outcomes = _task_outcomes(norm_cases, pass_threshold)
        for task_name, outcome in outcomes.items():
            histories.setdefault(task_name, []).append(outcome if outcome in {"pass", "fail"} else "exception")
        comparable = sum(outcome in {"pass", "fail"} for outcome in outcomes.values())
        passed = sum(outcome == "pass" for outcome in outcomes.values())
        score = round(passed / comparable, 6) if comparable > 0 else None
        record = {
            "genid": evaluated_genid,
            "rollout_genid": run_genid,
            "rollout_gen_num": gen_num,
            "score": score,
            "passed": passed,
            "comparable": comparable,
        }
        generations.append(record)
        if run_genid == str(ctx.genid):
            current_parent_entry = record

    scored = [entry for entry in generations if entry["score"] is not None]
    best = max(
        scored,
        key=lambda entry: (float(entry["score"]), int(entry["passed"]), -int(entry["rollout_gen_num"])),
        default=None,
    )
    best_ever = (
        {
            "genid": str(best["genid"]),
            "rollout_genid": str(best["rollout_genid"]),
            "score": float(best["score"]),
            "passed": int(best["passed"]),
            "comparable": int(best["comparable"]),
        }
        if best is not None
        else None
    )
    return {
        "source": "rollouts",
        "best_ever": best_ever,
        "current_parent": current_parent_entry,
        "generations": generations,
        "stability": _compute_stability(histories),
    }


def _history_analysis(
    ctx: OperatorContext,
    checkout: Path,
    current_cases: list[Case],
    field_limit: int,
    pass_threshold: float,
) -> Case:
    source = str(ctx.config.get("history_source") or "archive")
    if source == "auto":
        source = "rollouts" if _has_private_gate_split(checkout, ctx.workspace) else "archive"
    if source == "rollouts":
        return _rollout_history_analysis(ctx, current_cases, field_limit, pass_threshold)
    return _archive_analysis(ctx)


_KNOWN_HEADINGS = (
    "ROOT CAUSE:",
    "FAILURE POINT:",
    "WHAT SHOULD HAVE BEEN DONE:",
    "GENERAL LESSON:",
    "PASS VS FAIL:",
    "KEY STRATEGY:",
    "SUCCESS FACTORS:",
    "REUSABLE PATTERN:",
    "FRAGILITY RISK:",
    "ANALYSIS UNAVAILABLE:",
    "TRACE EVIDENCE:",
    "NEXT ACTION:",
)


def _strip_heading_markup(line: str) -> str:
    cleaned = line.strip()
    cleaned = re.sub(r"^#+\s*", "", cleaned)
    cleaned = cleaned.strip("*_` ").strip()
    return cleaned


def _match_heading(line: str) -> tuple[str | None, str]:
    cleaned = _strip_heading_markup(line)
    upper = cleaned.upper()
    for heading in _KNOWN_HEADINGS:
        if upper.startswith(heading):
            remainder = cleaned[len(heading) :].lstrip("*_`: ").strip()
            return heading, remainder
    return None, ""


def _diagnosis_line(response: str, mode: str = "debug") -> str:
    lines = [line.strip() for line in response.splitlines() if line.strip()]
    if not lines:
        return "(empty debugger response)"
    priorities = (
        ("KEY STRATEGY:", "REUSABLE PATTERN:", "SUCCESS FACTORS:", "FRAGILITY RISK:")
        if mode == "summary"
        else ("ROOT CAUSE:", "FAILURE POINT:", "GENERAL LESSON:", "ANALYSIS UNAVAILABLE:")
    )
    for target in priorities:
        for index, line in enumerate(lines):
            heading, remainder = _match_heading(line)
            if heading != target:
                continue
            if remainder:
                return f"{target} {_clip(remainder, 240)}"
            collected: list[str] = []
            for follow in lines[index + 1 :]:
                next_heading, _ = _match_heading(follow)
                if next_heading is not None or follow.startswith("#"):
                    break
                collected.append(follow)
                if sum(len(part) for part in collected) >= 240:
                    break
            if collected:
                return f"{target} {_clip(' '.join(collected), 240)}"
    for line in lines:
        heading, remainder = _match_heading(line)
        if heading is None or remainder:
            return _clip(line, 240)
    return _clip(lines[0], 240)


_SYNTHESIS_PROMPT = """You are the AHE cross-task debugger synthesizer.
Read the structured per-task debugger findings, change attribution, and task stability from `{evidence_path}`.

Produce a concise Markdown synthesis (under 500 words) with EXACTLY these sections:
## Cross-Task Root-Cause Clusters
Group recurring failures and timeouts into 2-5 harness-level failure patterns, citing the exact affected task names and root mechanisms.

## Attribution & Regression Assessment
Summarize whether the previous generation's edits worked (`change_evaluation`), call out any HARMFUL verdicts or unattributed regressions, and distinguish persistent failures (`stable_fail`) from flaky tasks (`unstable` / `possibly_unstable`).

## Top Recommended Harness Actions
Rank 1-3 highest-leverage, generalizable harness fixes (specifying the target component level: prompt, tool usage, execution loop, timeout/output handling, or error recovery). Do NOT propose task-specific hacks or mention benchmark answers."""


def _synthesis_runner_prompt(config: dict[str, Any]) -> str:
    prompt = _SYNTHESIS_PROMPT.format(evidence_path=SYNTHESIS_EVIDENCE_PATH)
    if not uses_miniswe_meta_submission(config):
        return prompt
    return (
        prompt + "\n\n# MiniSWE submission protocol\n\n"
        "Every response must include a Bash tool call. Use Bash to inspect the mounted evidence as needed. "
        f"Write the complete requested synthesis Markdown to `/logs/artifacts/{SYNTHESIS_RESPONSE_FILE}`, then finish "
        "with a standalone Bash tool call that executes `echo COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT`. Do not modify "
        "the experiment workspace."
    )


def _synthesize_overview(
    checkout: Path,
    ctx: OperatorContext,
    results: list[DebuggerResult],
    history_analysis: Case,
    change_evaluation: Case,
) -> tuple[str | None, dict[str, Any], str | None]:
    if ctx.config.get("synthesize_overview") is not True or not results:
        return None, {}, None
    debugger = ctx.config.get("debugger")
    nested = debugger if isinstance(debugger, dict) else {}
    timeout_s = float(
        ctx.config.get("synthesis_timeout_s") or ctx.config.get("timeout_per_task") or nested.get("timeout_s") or 600
    )
    runner_config = _debugger_runner_config(checkout, ctx.config)
    runner_ctx = replace(ctx, config=runner_config)
    synthesis_payload = {
        "history_source": history_analysis.get("source"),
        "best_ever": history_analysis.get("best_ever"),
        "current_parent": history_analysis.get("current_parent"),
        "stability": history_analysis.get("stability"),
        "change_evaluation": {
            key: change_evaluation.get(key)
            for key in (
                "status",
                "after_auto_rollback",
                "baseline_genid",
                "baseline_score",
                "parent_score",
                "score_delta",
                "net_transitions",
                "has_harmful_change",
                "change_evaluations",
                "unattributed_regressions",
                "summary",
            )
            if key in change_evaluation
        },
        "failed_task_reports": [
            {
                "task_name": r.job.task_name,
                "n_pass": r.job.n_pass,
                "n_fail": r.job.n_fail,
                "n_timeout": r.job.n_timeout,
                "report": _clip(r.response, 2400),
            }
            for r in results
            if r.job.mode == "debug"
        ],
        "passed_task_summaries": [
            {
                "task_name": r.job.task_name,
                "summary": _diagnosis_line(r.response, mode="summary"),
            }
            for r in results
            if r.job.mode == "summary"
        ],
    }
    try:
        agent_res = run_readonly_agent(
            checkout,
            _synthesis_runner_prompt(runner_config),
            runner_ctx,
            output_dir=ctx.run_dir / "analyze" / "debugger" / "_overview_synthesis",
            job_name="ahe-overview-synthesis",
            timeout_s=timeout_s,
            input_files={"synthesis-input.json": json.dumps(synthesis_payload, indent=2, sort_keys=True) + "\n"},
        )
    except AgentCommandError as exc:
        return None, dict(exc.usage), _clip(str(exc), 500)
    text = agent_res.output.strip()
    if not text:
        return None, dict(agent_res.usage), "empty overview synthesis response"
    return text, dict(agent_res.usage), None


def _reports(
    root: Path,
    results: list[DebuggerResult],
    archive_analysis: Case,
    *,
    synthesis: str | None = None,
) -> tuple[str, list[str]]:
    detail_dir = root / "analysis" / "detail"
    detail_dir.mkdir(parents=True, exist_ok=True)
    details: list[str] = []
    artifacts: list[str] = []
    for result in results:
        job = result.job
        labels = [
            "PASS"
            if case.get("outcome") == "passed"
            else "TIMEOUT"
            if case.get("outcome") in {"timeout", "incomplete"}
            else "FAIL"
            for case in job.cases
        ]
        failing_verifier = [
            str(case.get("verifier_output") or "") for case in job.cases if case.get("outcome") != "passed"
        ]
        detail = (
            f"# AHE Debugger Detail: {job.task_name}\n\n"
            f"- Pass: {job.n_pass}\n- Fail: {job.n_fail}\n- Timeout: {job.n_timeout}\n"
            f"- Traces: {', '.join(labels)}\n\n"
            f"## LLM debugger response\n\n{result.response}\n\n"
            f"## Failing verifier evidence\n\n{json.dumps(failing_verifier, indent=2)}\n\n"
            f"## Bounded cases\n\n```json\n{json.dumps(job.cases, indent=2, sort_keys=True)}\n```\n"
        )
        relative = f"analyze/analysis/detail/{_safe_task_name(job.task_name)}.md"
        (root.parent / relative).write_text(detail)
        workspace_relative = f"runs/{root.parent.name}/{relative}"
        details.append(
            f"# Detail: {job.task_name}\n\n"
            f"- Pass: {job.n_pass}\n- Fail: {job.n_fail}\n- Timeout: {job.n_timeout}\n"
            f"- Traces: {', '.join(labels)}\n"
            f"- Full bounded evidence: `{workspace_relative}`\n\n"
            f"## LLM debugger response\n\n{result.response}\n\n"
            f"## Failing verifier evidence\n\n{json.dumps(failing_verifier, indent=2)}\n"
        )
        artifacts.append(relative)
    lines = ["# AHE Debugger Overview", ""]
    if synthesis:
        (root / "analysis" / "synthesis.md").write_text(synthesis + "\n", encoding="utf-8")
        artifacts.append("analyze/analysis/synthesis.md")
        lines.extend(["## Cross-Task Synthesis", "", synthesis.strip(), ""])
    for mode, title in (("debug", "Failures and timeouts"), ("summary", "All-pass summaries")):
        lines.extend([f"## {title}", ""])
        matches = [result for result in results if result.job.mode == mode]
        lines.extend(
            [f"- **{result.job.task_name}**: {_diagnosis_line(result.response, mode=mode)}" for result in matches]
            or ["- None"]
        )
        lines.append("")
    best = archive_analysis.get("best_ever")
    source_label = "train rollouts" if archive_analysis.get("source") == "rollouts" else "canonical archive"
    lines.extend(["## Best Ever", ""])
    if isinstance(best, dict):
        extra = (
            f" ({best.get('passed')}/{best.get('comparable')}, source={source_label})"
            if best.get("passed") is not None and best.get("comparable") is not None
            else ""
        )
        lines.append(f"- generation {best.get('genid')}: score={best.get('score')}{extra}")
    else:
        lines.append(f"- No eligible evaluation yet (source={source_label})")
    lines.extend(["", "## Task Stability", ""])
    stability = _dict(archive_analysis.get("stability"))
    for key, label in (
        ("stable_pass", "stable pass"),
        ("stable_fail", "stable fail"),
        ("unstable", "unstable"),
        ("possibly_unstable", "possibly unstable"),
        ("infra_only", "infrastructure only"),
    ):
        tasks = [str(task) for task in _list(stability.get(key))]
        lines.append(f"- {label} ({len(tasks)}): {', '.join(tasks) if tasks else 'None'}")
    lines.append("")
    overview = "\n".join(lines).rstrip() + "\n"
    (root / "analysis" / "overview.md").write_text(overview)
    return overview + "\n" + "\n\n".join(details), artifacts


class AheAnalyze(AnalyzeOperator):
    def analyze(self, checkout: Path, ctx: OperatorContext) -> AnalyzeResult:
        raw_cases, error = _load_cases(ctx.run_dir / "rollout" / "cases.json")
        if error:
            raise RuntimeError(error)
        field_limit = _positive_int(ctx.config.get("field_limit"), 2000)
        pass_threshold = _pass_threshold(ctx.config.get("pass_threshold", 1.0))
        cases = [_normalize(case, field_limit) for case in raw_cases]
        jobs = _build_jobs(
            cases,
            _positive_int(ctx.config.get("max_tasks"), 90),
            pass_threshold,
        )
        results = _run_debugger_jobs(checkout, ctx, jobs)
        overview = _overview(cases, jobs, None)
        root = ctx.run_dir / "analyze"
        evidence = root / "evidence"
        root.mkdir(parents=True, exist_ok=True)
        evidence.mkdir(parents=True, exist_ok=True)
        history_analysis = _history_analysis(ctx, checkout, cases, field_limit, pass_threshold)
        _write_json(root / "analysis" / "history_analysis.json", history_analysis)
        change_evaluation = _change_evaluation(
            ctx,
            cases,
            field_limit,
            pass_threshold,
            history_analysis=history_analysis,
        )
        _write_json(root / "analysis" / "change_evaluation.json", change_evaluation)
        synthesis_text, synthesis_usage, synthesis_error = _synthesize_overview(
            checkout,
            ctx,
            results,
            history_analysis,
            change_evaluation,
        )
        rendered, detail_artifacts = _reports(root, results, history_analysis, synthesis=synthesis_text)
        (root / "feedback.md").write_text(rendered)
        (evidence / "selected.md").write_text(rendered)
        _write_json(evidence / "overview.json", overview)
        selected = [case for job in jobs for case in job.cases]
        _write_jsonl(evidence / "cases.jsonl", selected)
        summary = {key: value for key, value in overview.items() if key != "cases"}
        summary["history_source"] = history_analysis.get("source", "archive")
        summary["debugger_usd"] = round(sum(float(result.usage.get("usd") or 0) for result in results), 6)
        summary["debugger_errors"] = sum(result.error is not None for result in results)
        if ctx.config.get("synthesize_overview") is True:
            summary["synthesis_usd"] = round(float(synthesis_usage.get("usd") or 0), 6)
            summary["synthesis_ok"] = synthesis_text is not None
            if synthesis_error is not None:
                summary["synthesis_error"] = synthesis_error
        return AnalyzeResult(summary=summary, artifacts=[*ARTIFACTS, *detail_artifacts])


if __name__ == "__main__":
    sdk.main(AheAnalyze, config_schema=CONFIG)
