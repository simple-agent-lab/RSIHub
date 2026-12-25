"""Run RRSI three-lens batch analysis (failure_modes, capability_gaps, success_habits) over Train rollouts."""

from __future__ import annotations

import concurrent.futures
import json
import os
import re
from collections import defaultdict
from pathlib import Path
from typing import Any

from evolve.agent import AgentCommandError
from evolve.config import operator_blocks, operator_runtime_config
from evolve.frozen import sdk
from evolve.frozen.config import Config, boolean, integer, number, string
from evolve.frozen.config import object as object_field
from evolve.frozen.interfaces import AnalyzeOperator, AnalyzeResult, OperatorContext
from library._methods_shared.rrsi import read_json_safe, rrsi_state_dir, write_json_atomic
from library._shared.runners import run_readonly_agent


def _positive_timeouts(config: dict[str, object]) -> None:
    for key in ("timeout_per_task", "analyst_timeout_s"):
        val = config.get(key)
        if val is not None and float(val) <= 0:
            raise ValueError(f"{key} must be positive")


CONFIG = Config(
    {
        "n_fail_traces": integer(
            default=30,
            minimum=1,
            description="Maximum low-scoring Train tasks inspected per round.",
        ),
        "n_success_traces": integer(
            default=6,
            minimum=0,
            description="Maximum high-scoring Train tasks inspected per round.",
        ),
        "max_concurrent": integer(
            default=6,
            minimum=1,
            description="Maximum concurrent read-only Harbor digester subagents.",
        ),
        "timeout_per_task": number(
            default=300.0,
            description="Timeout in seconds for each per-task digester run.",
        ),
        "analyst_timeout_s": number(
            default=600.0,
            description="Timeout in seconds for the batch three-lens synthesis call.",
        ),
        "field_limit": integer(
            default=3000,
            minimum=200,
            description="Maximum characters per rendered trace field passed to digesters.",
        ),
        "pass_threshold": number(
            default=1.0,
            description="Reward threshold separating passing and failing Train rollouts.",
        ),
        "llm_mode": string(
            default="auto",
            choices=("auto", "on", "off"),
            description="Whether to run Harbor LLM digesters + batch analyst ('auto', 'on', or 'off').",
        ),
        "fallback_deterministic": boolean(
            default=True,
            description="Fall back gracefully to deterministic clustering if a Harbor read-only call fails.",
        ),
        "agent": string(description="Optional Harbor agent override for read-only digester/analyst runs."),
        "model": string(description="Optional model override for read-only digester/analyst runs."),
        "agent_kwargs": object_field(additional_properties=True),
    },
    refine=_positive_timeouts,
)

CAPABILITY_MARKERS = (
    "timeout",
    "timed out",
    "truncat",
    "context_length",
    "max_tokens",
    "format_error",
    "parse",
    "permission denied",
    "command not found",
    "no such file",
)

DIGESTER_RESPONSE_FILE = "rrsi-digest.json"
ANALYST_RESPONSE_FILE = "rrsi-analysis-report.json"


def _clip(text: object, limit: int) -> str:
    raw = text if isinstance(text, str) else json.dumps(text, ensure_ascii=False, sort_keys=True)
    raw = raw.strip()
    if len(raw) <= limit:
        return raw
    keep = max(80, limit - 48)
    return raw[:keep] + f"\n...[truncated {len(raw) - keep} chars]..."


def _extract_json_object(raw: str) -> dict[str, Any] | None:
    text = (raw or "").strip()
    candidates = [text]
    candidates.extend(re.findall(r"```(?:json)?\s*(\{.*?\})\s*```", text, flags=re.DOTALL))
    brace = re.search(r"\{.*\}", text, flags=re.DOTALL)
    if brace:
        candidates.append(brace.group(0))
    for blob in candidates:
        if not blob:
            continue
        try:
            parsed = json.loads(blob)
        except json.JSONDecodeError:
            continue
        if isinstance(parsed, dict):
            return parsed
    return None


def _load_rollout_cases(run_dir: Path) -> list[dict[str, Any]]:
    cases_path = run_dir / "rollout" / "cases.json"
    raw = read_json_safe(cases_path)
    if isinstance(raw, list):
        return [item for item in raw if isinstance(item, dict)]
    if isinstance(raw, dict) and isinstance(raw.get("cases"), list):
        return [item for item in raw["cases"] if isinstance(item, dict)]
    jsonl_path = run_dir / "rollout" / "evidence" / "raw_traces.jsonl"
    if jsonl_path.is_file():
        out: list[dict[str, Any]] = []
        for line in jsonl_path.read_text(encoding="utf-8", errors="replace").splitlines():
            if not line.strip():
                continue
            try:
                item = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(item, dict):
                out.append(item)
        return out
    return []


def _case_reward(case: dict[str, Any], pass_threshold: float) -> float:
    reward = case.get("reward")
    if isinstance(reward, (int, float)) and not isinstance(reward, bool):
        return float(reward)
    return 1.0 if str(case.get("outcome") or "") == "passed" else 0.0


def _infer_lens(case: dict[str, Any], reward: float, pass_threshold: float) -> str:
    if reward >= pass_threshold:
        return "success"
    blob = " ".join(
        str(case.get(k) or "")
        for k in ("outcome", "exception", "exception_type", "exception_message", "failure_reason", "verifier_output")
    ).lower()
    if any(marker in blob for marker in CAPABILITY_MARKERS):
        return "capability_gap"
    return "failure"


def _render_case_trace(case: dict[str, Any], field_limit: int) -> str:
    task_id = str(case.get("task_name") or case.get("task_id") or "unknown-task")
    reward = case.get("reward")
    outcome = case.get("outcome")
    parts = [
        f"TASK: {task_id}",
        f"OUTCOME: {outcome} | REWARD: {reward}",
    ]

    def section(label: str, value: Any) -> None:
        if value:
            # Bound each event independently so that the final turns survive a long trace.
            entries = value if isinstance(value, list) else [value]
            parts.append(f"=== {label} ===\n" + "\n".join(_clip(entry, field_limit) for entry in entries))

    section("PROMPT / INSTRUCTION", case.get("full_instruction") or case.get("instruction") or case.get("prompt"))
    events = case.get("trajectory_events") or case.get("events") or case.get("steps")
    if isinstance(events, list) and all(isinstance(event, dict) for event in events):
        # Messages, actions and results have separate budgets within each turn.
        for idx, event in enumerate(events):
            lines = [f"{key}: {_clip(value, field_limit)}" for key, value in event.items() if value or value == 0]
            parts.append(f"=== STEP {event.get('step', idx)} ===\n" + "\n".join(lines))
    else:
        section("AGENT TRAJECTORY / STEPS", events or case.get("trajectory"))
    if not events:
        section("AGENT MESSAGES", case.get("agent_messages"))
        section("TOOL CALLS", case.get("tool_calls"))
        section("OBSERVATIONS", case.get("observations"))
    section("AGENT OUTPUT", case.get("raw_agent_output") or case.get("agent_output"))
    exception = case.get("exception") or {"type": case.get("exception_type"), "message": case.get("exception_message")}
    if not isinstance(exception, dict) or any(exception.values()):
        section("EXCEPTION", exception)
    section("VERIFIER OUTPUT", case.get("verifier_output"))
    return "\n\n".join(parts)


def _readonly_runner_config(checkout: Path, analyze_config: dict[str, Any]) -> dict[str, Any]:
    mutate_cfg: dict[str, Any] = {}
    try:
        blocks = operator_blocks(checkout)
        mutate_cfg = dict(operator_runtime_config(blocks, "mutate"))
    except Exception:
        mutate_cfg = {}

    cfg: dict[str, Any] = {
        "runner": mutate_cfg.get("runner", "harbor"),
        "agent": analyze_config.get("agent") or mutate_cfg.get("agent") or "codex",
        "model": analyze_config.get("model") or mutate_cfg.get("model") or "gpt-5.4",
    }
    for key in ("environment", "environment_kwargs", "image", "agent_env", "use_evolved_agent"):
        if key in mutate_cfg:
            cfg[key] = mutate_cfg[key]
    if isinstance(analyze_config.get("agent_kwargs"), dict):
        cfg["agent_kwargs"] = dict(analyze_config["agent_kwargs"])
    elif isinstance(mutate_cfg.get("agent_kwargs"), dict):
        # Keep read-only reasoning fast and bounded
        inherited = dict(mutate_cfg["agent_kwargs"])
        if inherited.get("reasoning_effort") == "xhigh":
            inherited["reasoning_effort"] = "high"
        cfg["agent_kwargs"] = inherited
    return cfg


def _should_use_llm(llm_mode: str, runner_cfg: dict[str, Any]) -> bool:
    mode = (llm_mode or "auto").strip().lower()
    if mode == "off":
        return False
    if mode == "on":
        return True
    if os.environ.get("EVAL_STUB") == "1":
        return False
    return str(runner_cfg.get("runner") or "harbor") == "harbor"


def _deterministic_digest(case: dict[str, Any], lens: str, field_limit: int) -> dict[str, Any]:
    task_id = str(case.get("task_name") or case.get("task_id") or "unknown-task")
    exception = case.get("exception")
    if isinstance(exception, dict) and not any(exception.values()):
        exception = None
    verifier = _clip(
        case.get("verifier_output") or exception or case.get("exception_message") or "",
        min(600, field_limit),
    )
    outcome = str(case.get("outcome") or "failed")
    if lens == "success":
        return {
            "task_id": task_id,
            "lens": "success",
            "habits": [
                {
                    "habit": "verify_deliverable_before_completion",
                    "where_shown": "final verification steps",
                }
            ],
            "risk_if_removed": "Removing explicit pre-completion verification causes silent deliverable regressions.",
        }
    if lens == "capability_gap":
        why = verifier or f"Episode ended with {outcome} due to timeout, output truncation, or tool/environment limits."
        return {
            "task_id": task_id,
            "lens": "capability_gap",
            "wanted": "Complete long-horizon command execution and inspect full error context cleanly.",
            "why_couldnt": why[:300],
            "evidence": [{"where": "terminal/verifier tail", "quote": (verifier or outcome)[:180]}],
            "workaround_seen": "none",
        }
    blocker = (
        "Episode timed out without bounded convergence or final submission."
        if "timeout" in outcome.lower()
        else "Agent submitted without verifying all required deliverables against concrete checks."
    )
    return {
        "task_id": task_id,
        "lens": "failure",
        "blocker": blocker,
        "narrative": f"Task '{task_id}' finished with outcome='{outcome}'. Verifier/error summary: {(verifier or 'no verifier output')[:240]}",
        "evidence": [{"where": "verifier", "quote": (verifier or outcome)[:180]}],
        "verifier_evidence": (verifier or outcome)[:240],
        "needed_instead": "Run a bounded verification check on requested outputs/exit codes and fix discrepancies before submitting.",
    }


def _classify_failure_slug(digest: dict[str, Any], prior_mode_names: list[str]) -> tuple[str, str, str]:
    blob = " ".join(
        str(digest.get(k) or "") for k in ("blocker", "narrative", "verifier_evidence", "why_couldnt", "wanted")
    ).lower()
    candidates = [
        (
            "timeout_or_unbounded_exploration",
            ("timeout", "timed out", "step limit", "hung", "infinite"),
            "Agent exhausts episode time or step budget on long-running commands or repeated retries without converging.",
            "Bound long-running command waits, detect non-progressing retry loops early, and pivot or verify within budget.",
        ),
        (
            "output_truncation_or_context_loss",
            ("truncat", "context", "max_output", "token", "lost"),
            "Critical error details or earlier task constraints are lost to output truncation or context window growth.",
            "Preserve head+tail error tracebacks and pin original task requirements across long trajectories.",
        ),
        (
            "parse_or_tool_invocation_error",
            ("parse", "format_error", "syntaxerror", "invalid json", "command not found", "tool"),
            "Malformed action formatting or unrecovered command/tool invocation errors derail execution.",
            "Validate command/action syntax and recover cleanly from nonzero exit codes before proceeding.",
        ),
        (
            "premature_completion_without_verification",
            ("assert", "fail", "missing", "not found", "mismatch", "wrong", "verify", "deliverable"),
            "Agent terminates before running a concrete end-to-end check confirming every requested output and edge case.",
            "Perform one bounded verification pass checking file paths, formats, and test assertions prior to final submission.",
        ),
    ]
    for slug, keywords, desc, needed in candidates:
        if any(kw in blob for kw in keywords):
            # Preserve matching prior mode name if semantically identical
            for prior in prior_mode_names:
                if prior == slug:
                    return prior, desc, needed
            return slug, desc, needed
    default_slug = (
        prior_mode_names[0]
        if "premature_completion_without_verification" in prior_mode_names
        else "premature_completion_without_verification"
    )
    return (
        default_slug,
        "Agent completes without confirming all deliverable requirements under realistic edge cases.",
        "Verify every requested artifact, exit code, and format constraint with a bounded check before submitting.",
    )


def _deterministic_three_lens_report(
    digests: list[dict[str, Any]],
    prior_modes: list[dict[str, Any]],
    prior_habits: list[dict[str, Any]],
) -> dict[str, Any]:
    prior_mode_names = [str(m.get("mode")) for m in prior_modes if isinstance(m, dict) and m.get("mode")]
    prior_habit_names = [str(h.get("habit")) for h in prior_habits if isinstance(h, dict) and h.get("habit")]

    mode_buckets: dict[str, dict[str, Any]] = {}
    gap_buckets: dict[str, dict[str, Any]] = {}
    habit_tasks: list[str] = []

    for digest in digests:
        lens = str(digest.get("lens") or "failure")
        task_id = str(digest.get("task_id") or "unknown")
        if lens == "success":
            habit_tasks.append(task_id)
            continue
        if lens == "capability_gap":
            slug, desc, _ = _classify_failure_slug(digest, prior_mode_names)
            gap_key = f"scaffold_{slug}"
            entry = gap_buckets.setdefault(
                gap_key,
                {
                    "gap": gap_key,
                    "n_tasks": 0,
                    "affected_tasks": [],
                    "description": str(digest.get("why_couldnt") or desc)[:260],
                    "representative_evidence": [],
                },
            )
            entry["n_tasks"] += 1
            entry["affected_tasks"].append(task_id)
            ev_list = digest.get("evidence")
            quote = (
                ev_list[0].get("quote", "")
                if isinstance(ev_list, list) and ev_list and isinstance(ev_list[0], dict)
                else ""
            )
            if len(entry["representative_evidence"]) < 3:
                entry["representative_evidence"].append(
                    {"task_id": task_id, "where": "trace", "quote": str(quote)[:180]}
                )
            continue

        slug, desc, needed = _classify_failure_slug(digest, prior_mode_names)
        entry = mode_buckets.setdefault(
            slug,
            {
                "mode": slug,
                "n_tasks": 0,
                "affected_tasks": [],
                "description": desc,
                "needed_instead": needed,
                "representative_evidence": [],
            },
        )
        entry["n_tasks"] += 1
        entry["affected_tasks"].append(task_id)
        ev_list = digest.get("evidence")
        quote = (
            ev_list[0].get("quote", "")
            if isinstance(ev_list, list) and ev_list and isinstance(ev_list[0], dict)
            else str(digest.get("verifier_evidence") or "")
        )
        if len(entry["representative_evidence"]) < 4:
            entry["representative_evidence"].append(
                {"task_id": task_id, "where": "verifier", "quote": str(quote)[:180]}
            )

    ranked_modes = sorted(mode_buckets.values(), key=lambda item: (-int(item["n_tasks"]), str(item["mode"])))
    ranked_gaps = sorted(gap_buckets.values(), key=lambda item: (-int(item["n_tasks"]), str(item["gap"])))

    habit_name = (
        prior_habit_names[0]
        if "verify_deliverable_before_completion" in prior_habit_names
        else "verify_deliverable_before_completion"
    )
    success_habits = (
        [
            {
                "habit": habit_name,
                "n_tasks": len(habit_tasks),
                "description": "Inspect environment state first, make targeted changes, and run a bounded verification command before submitting.",
                "risk_if_broken": "Aggressive prompt rewrites or unbounded hooks can disrupt clean task completion on already-passing tasks.",
            }
        ]
        if habit_tasks or prior_habits
        else []
    )
    return {
        "failure_modes": ranked_modes,
        "capability_gaps": ranked_gaps,
        "success_habits": success_habits,
    }


def _run_harbor_digester(
    checkout: Path,
    ctx: OperatorContext,
    runner_cfg: dict[str, Any],
    *,
    idx: int,
    case: dict[str, Any],
    lens: str,
    rendered_trace: str,
    timeout_s: float,
    fallback_deterministic: bool,
) -> dict[str, Any]:
    task_id = str(case.get("task_name") or case.get("task_id") or f"task-{idx}")
    safe_id = re.sub(r"[^A-Za-z0-9_.-]+", "-", task_id)[:40]
    out_dir = ctx.run_dir / "analyze" / "judge" / f"digester-{idx:02d}-{safe_id}"
    schema_hint = (
        '{"task_id": "...", "lens": "success", "habits": [{"habit": "snake_case", "where_shown": "..."}], "risk_if_removed": "..."}'
        if lens == "success"
        else (
            '{"task_id": "...", "lens": "capability_gap", "wanted": "...", "why_couldnt": "...", "evidence": [{"where": "...", "quote": "..."}]}'
            if lens == "capability_gap"
            else '{"task_id": "...", "lens": "failure", "blocker": "...", "narrative": "...", "evidence": [{"where": "...", "quote": "..."}], "verifier_evidence": "...", "needed_instead": "..."}'
        )
    )
    prompt = (
        "You are an RRSI read-only trajectory digester. Inspect `/app/task/inputs/trace.txt` "
        f"under lens `{lens}` and return a compact, evidence-anchored JSON object matching:\n"
        f"{schema_hint}\n"
        "Rules: keep quotes short and exact; do not prescribe task-specific answers; output STRICT JSON only."
    )
    sub_ctx = OperatorContext(
        workspace=ctx.workspace,
        checkout=checkout,
        run_dir=ctx.run_dir,
        genid=ctx.genid,
        parent=ctx.parent,
        round=ctx.round,
        fan_out=ctx.fan_out,
        config=runner_cfg,
        rng=ctx.rng,
        timeout_s=timeout_s,
    )
    try:
        res = run_readonly_agent(
            checkout,
            prompt,
            sub_ctx,
            output_dir=out_dir,
            job_name=f"rrsi-digester-{idx:02d}-{safe_id}",
            timeout_s=timeout_s,
            input_files={"trace.txt": rendered_trace},
            response_file=DIGESTER_RESPONSE_FILE,
        )
        parsed = _extract_json_object(res.output)
        field = {"success": "habits", "failure": "blocker", "capability_gap": "wanted"}[lens]
        if not isinstance(parsed, dict) or parsed.get("lens", lens) != lens or not parsed.get(field):
            raise ValueError(f"Invalid {lens} digest for {task_id}")
        if lens == "success" and (
            not isinstance(parsed[field], list)
            or not all(isinstance(h, dict) and h.get("habit") for h in parsed[field])
        ):
            raise ValueError(f"Invalid success habits for {task_id}")
        return {**parsed, "task_id": task_id, "lens": lens, "source": "model"}
    except (AgentCommandError, RuntimeError, ValueError):
        if not fallback_deterministic:
            raise
    return {**_deterministic_digest(case, lens, 1200), "source": "fallback"}


def _run_harbor_batch_analyst(
    checkout: Path,
    ctx: OperatorContext,
    runner_cfg: dict[str, Any],
    *,
    digests: list[dict[str, Any]],
    prior_modes: list[dict[str, Any]],
    prior_habits: list[dict[str, Any]],
    timeout_s: float,
    fallback_deterministic: bool,
) -> dict[str, Any]:
    out_dir = ctx.run_dir / "analyze" / "judge" / "batch-analyst"
    analyst_input = {
        "digests": digests,
        "prior_failure_modes": [
            {"mode": m.get("mode"), "description": m.get("description")} for m in prior_modes if isinstance(m, dict)
        ],
        "prior_success_habits": [
            {"habit": h.get("habit"), "description": h.get("description")} for h in prior_habits if isinstance(h, dict)
        ],
    }
    prompt = (
        "You are the RRSI batch analyst. Read `/app/task/inputs/digests.json` and aggregate the per-task digests "
        "into a three-lens JSON report with keys `failure_modes`, `capability_gaps`, and `success_habits`:\n"
        '{"failure_modes": [{"mode": "snake_case", "n_tasks": 1, "affected_tasks": ["..."], '
        '"description": "entity-free mechanism", "needed_instead": "...", '
        '"representative_evidence": [{"task_id": "...", "where": "...", "quote": "..."}]}], '
        '"capability_gaps": [{"gap": "snake_case", "n_tasks": 1, "affected_tasks": ["..."], '
        '"description": "entity-free gap", "representative_evidence": [...]}], '
        '"success_habits": [{"habit": "snake_case", "n_tasks": 1, '
        '"description": "entity-free reusable habit", "risk_if_broken": "..."}]}\n'
        "Rules: merge duplicate mechanisms; rank failure_modes by impact; keep prior mode/habit names when the same "
        "mechanism recurs; keep descriptions task-agnostic and entity-free. Output STRICT JSON only."
    )
    sub_ctx = OperatorContext(
        workspace=ctx.workspace,
        checkout=checkout,
        run_dir=ctx.run_dir,
        genid=ctx.genid,
        parent=ctx.parent,
        round=ctx.round,
        fan_out=ctx.fan_out,
        config=runner_cfg,
        rng=ctx.rng,
        timeout_s=timeout_s,
    )
    try:
        res = run_readonly_agent(
            checkout,
            prompt,
            sub_ctx,
            output_dir=out_dir,
            job_name=f"rrsi-analyst-gen-{re.sub(r'[^A-Za-z0-9_.-]+', '-', str(ctx.genid))}",
            timeout_s=timeout_s,
            input_files={"digests.json": json.dumps(analyst_input, ensure_ascii=False, indent=2)},
            response_file=ANALYST_RESPONSE_FILE,
        )
        parsed = _extract_json_object(res.output)
        keys = ("failure_modes", "capability_gaps", "success_habits")
        if not isinstance(parsed, dict) or not all(
            isinstance(parsed.get(key), list) and all(isinstance(item, dict) for item in parsed[key]) for key in keys
        ):
            raise ValueError("Invalid RRSI batch analysis")
        return {**{key: parsed[key] for key in keys}, "source": "model"}
    except (AgentCommandError, RuntimeError, ValueError):
        if not fallback_deterministic:
            raise
    return {**_deterministic_three_lens_report(digests, prior_modes, prior_habits), "source": "fallback"}


def _render_feedback_markdown(
    report: dict[str, Any],
    digests: list[dict[str, Any]],
    total_cases: int,
    n_pass: int,
    n_fail: int,
) -> str:
    lines = [
        "# RRSI Three-Lens Trajectory Analysis Report (F_t)",
        "",
        f"- Train rollout summary: `{total_cases}` tasks (`{n_pass}` passed, `{n_fail}` non-passing; `{len(digests)}` traces digested)",
        "",
        "## 1. Ranked Failure Modes (`failure_modes`)",
    ]
    modes = report.get("failure_modes") or []
    if not modes:
        lines.append("- None observed on this rollout.")
    for idx, item in enumerate(modes, start=1):
        if not isinstance(item, dict):
            continue
        lines.append(
            f"{idx}. **`{item.get('mode', 'unnamed_mode')}`** (`n_tasks={item.get('n_tasks', 0)}`, "
            f"affected: `{', '.join(str(x) for x in (item.get('affected_tasks') or [])[:10])}`)"
        )
        lines.append(f"   - Mechanism: {item.get('description', '')}")
        if item.get("needed_instead"):
            lines.append(f"   - Needed instead: {item.get('needed_instead')}")

    lines.extend(["", "## 2. Capability Gaps (`capability_gaps`)"])
    gaps = report.get("capability_gaps") or []
    if not gaps:
        lines.append("- None flagged separately.")
    for idx, item in enumerate(gaps, start=1):
        if not isinstance(item, dict):
            continue
        lines.append(
            f"{idx}. **`{item.get('gap', 'unnamed_gap')}`** (`n_tasks={item.get('n_tasks', 0)}`, "
            f"affected: `{', '.join(str(x) for x in (item.get('affected_tasks') or [])[:10])}`)"
        )
        lines.append(f"   - Gap: {item.get('description', '')}")

    lines.extend(["", "## 3. Load-Bearing Success Habits (`success_habits` — DO NOT BREAK)"])
    habits = report.get("success_habits") or []
    if not habits:
        lines.append("- None recorded yet.")
    for idx, item in enumerate(habits, start=1):
        if not isinstance(item, dict):
            continue
        lines.append(f"{idx}. **`{item.get('habit', 'unnamed_habit')}`** (`n_tasks={item.get('n_tasks', 0)}`)")
        lines.append(f"   - Behavior: {item.get('description', '')}")
        if item.get("risk_if_broken"):
            lines.append(f"   - Regression risk if disrupted: {item.get('risk_if_broken')}")
    return "\n".join(lines) + "\n"


class RrsiAnalyze(AnalyzeOperator):
    """Produce RRSI's three-lens report ``F_t`` and per-task digests over Train rollouts."""

    def analyze(self, checkout: Path, ctx: OperatorContext) -> AnalyzeResult:
        n_fail_cap = int(ctx.config.get("n_fail_traces", 30))
        n_succ_cap = int(ctx.config.get("n_success_traces", 6))
        max_concurrent = max(1, int(ctx.config.get("max_concurrent", 6)))
        timeout_per_task = float(ctx.config.get("timeout_per_task", 300.0))
        analyst_timeout_s = float(ctx.config.get("analyst_timeout_s", 600.0))
        field_limit = int(ctx.config.get("field_limit", 3000))
        pass_threshold = float(ctx.config.get("pass_threshold", 1.0))
        llm_mode = str(ctx.config.get("llm_mode") or "auto")
        fallback_det = bool(ctx.config.get("fallback_deterministic", True))

        cases = _load_rollout_cases(ctx.run_dir)
        by_task: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for case in cases:
            tid = str(case.get("task_name") or case.get("task_id") or "").strip()
            if tid:
                by_task[tid].append(case)

        ranked_tasks = []
        for tid, task_cases in sorted(by_task.items()):
            rewards = [_case_reward(c, pass_threshold) for c in task_cases]
            ranked_tasks.append((sum(rewards) / len(rewards), tid, rewards))
        ranked_tasks.sort(key=lambda item: (item[0], item[1]))
        n_passed = sum(score >= pass_threshold for score, _, _ in ranked_tasks)

        # The two tails may overlap in a small batch. Use at most one trial per task.
        selected = []
        for idx, (_score, tid, rewards) in enumerate(ranked_tasks):
            if idx < n_fail_cap:
                reward = min(rewards)
            elif idx >= len(ranked_tasks) - n_succ_cap:
                reward = max(rewards)
            else:
                continue
            selected.append((reward, tid, by_task[tid][rewards.index(reward)]))

        state_dir = rrsi_state_dir(ctx.workspace)
        global_path = state_dir / "global_analysis.json"
        prior_global = read_json_safe(global_path)
        prior_modes = list(prior_global.get("failure_modes") or []) if isinstance(prior_global, dict) else []
        prior_habits = list(prior_global.get("success_habits") or []) if isinstance(prior_global, dict) else []

        runner_cfg = _readonly_runner_config(checkout, ctx.config)
        use_llm = bool(selected) and _should_use_llm(llm_mode, runner_cfg)

        digests: list[dict[str, Any]] = []
        if use_llm:
            with concurrent.futures.ThreadPoolExecutor(max_workers=min(max_concurrent, len(selected))) as pool:
                futures = [
                    pool.submit(
                        _run_harbor_digester,
                        checkout,
                        ctx,
                        runner_cfg,
                        idx=idx,
                        case=rep_case,
                        lens=_infer_lens(rep_case, mean_r, pass_threshold),
                        rendered_trace=_render_case_trace(rep_case, field_limit),
                        timeout_s=timeout_per_task,
                        fallback_deterministic=fallback_det,
                    )
                    for idx, (mean_r, _tid, rep_case) in enumerate(selected)
                ]
                digests = [fut.result() for fut in futures]
            report = _run_harbor_batch_analyst(
                checkout,
                ctx,
                runner_cfg,
                digests=digests,
                prior_modes=prior_modes,
                prior_habits=prior_habits,
                timeout_s=analyst_timeout_s,
                fallback_deterministic=fallback_det,
            )
        else:
            for mean_r, _tid, rep_case in selected:
                lens = _infer_lens(rep_case, mean_r, pass_threshold)
                digests.append(_deterministic_digest(rep_case, lens, field_limit))
            report = _deterministic_three_lens_report(digests, prior_modes, prior_habits)

        analyst_source = report.pop("source", "deterministic")
        model_digests = sum(d.get("source") == "model" for d in digests)
        provenance = {
            "used_llm": bool(model_digests) or analyst_source == "model",
            "analyst_source": analyst_source,
            "model_digests": model_digests,
            "fallback_digests": sum(d.get("source") == "fallback" for d in digests),
        }
        write_json_atomic(
            global_path,
            {
                "failure_modes": report.get("failure_modes") or [],
                "success_habits": report.get("success_habits") or [],
            },
        )

        analyze_dir = ctx.run_dir / "analyze"
        evidence_dir = analyze_dir / "evidence"
        write_json_atomic(analyze_dir / "analysis_report.json", report)
        write_json_atomic(analyze_dir / "digests.json", digests)
        write_json_atomic(
            evidence_dir / "diagnosis.json",
            {
                "schema": "rrsi_three_lens_v1",
                **provenance,
                "report": report,
                "digests": digests,
            },
        )
        markdown = _render_feedback_markdown(
            report,
            digests,
            total_cases=len(ranked_tasks),
            n_pass=n_passed,
            n_fail=len(ranked_tasks) - n_passed,
        )
        (analyze_dir / "feedback.md").write_text(markdown, encoding="utf-8")
        (evidence_dir / "selected.md").write_text(markdown, encoding="utf-8")

        summary = {
            "cases": len(ranked_tasks),
            "passed_tasks": n_passed,
            "failed_tasks": len(ranked_tasks) - n_passed,
            "digested_traces": len(digests),
            "failure_modes": len(report.get("failure_modes") or []),
            "capability_gaps": len(report.get("capability_gaps") or []),
            "success_habits": len(report.get("success_habits") or []),
            **provenance,
            "top_modes": [
                str(m.get("mode"))
                for m in (report.get("failure_modes") or [])[:5]
                if isinstance(m, dict) and m.get("mode")
            ],
        }
        return AnalyzeResult(
            summary=summary,
            artifacts=[
                "analyze/feedback.md",
                "analyze/analysis_report.json",
                "analyze/digests.json",
                "analyze/evidence/diagnosis.json",
                "analyze/evidence/selected.md",
            ],
        )


if __name__ == "__main__":
    sdk.main(RrsiAnalyze, config_schema=CONFIG)
