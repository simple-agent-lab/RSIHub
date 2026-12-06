"""A-Evolve strategy: distill recent task observations into workspace updates."""

# ruff: noqa: E402

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import yaml

from evolve.agent import AgentCommandError
from evolve.archive import rows_by_genid
from evolve.frozen import sdk
from evolve.frozen.config import array, boolean, integer, string
from evolve.frozen.interfaces import MutateOperator, MutateResult, OperatorContext
from evolve.patching import create_candidate_patch, load_surface_policy, patch_parent_ref
from library._shared.artifacts import render_artifact_guidance
from library._shared.runners import run_agent, runner_name
from library.mutate._config import WORKSPACE_CONFIG
from library.mutate._support.evidence import load_feedback
from library.mutate._support.workspace import workspace_contract

DEFAULT_INLINE_EVIDENCE_CHARS = 50_000
TRAJECTORY_ONLY_OPERATOR = "trajectory_only"
CONFIG = WORKSPACE_CONFIG.extend(
    {
        "trajectory_only": boolean(default=False),
        "evolve_prompts": boolean(default=True),
        "evolve_skills": boolean(default=True),
        "evolve_memory": boolean(default=True),
        "enforce_layer_scope": boolean(
            description=(
                "Reject mutations outside enabled A-Evolve workspace layers and validate "
                "prompt placeholders, SKILL.md frontmatter, and memory JSONL."
            ),
        ),
        "prompt_path": string(),
        "skills_dir": string(),
        "memory_dir": string(),
        "history_cycles": integer(default=2, minimum=1),
        "max_observations": integer(default=30, minimum=1),
        "feedback_chars": integer(default=300, minimum=1),
        "evidence_chars": integer(default=DEFAULT_INLINE_EVIDENCE_CHARS, minimum=1),
        "required_placeholders": array(string()),
    }
)


AEVOLVE_SYSTEM_PROMPT = """# A-Evolve Workspace Improvement

You are a meta-learning agent that improves another agent by modifying its
workspace files. Analyze recent task observations, identify recurring failure
patterns and transferable lessons, review draft skills, and make precise
workspace edits that should improve future task performance.

Guidelines:
- Quality over quantity. Only create skills that genuinely help future tasks.
- Treat each skill as one self-contained directory. Keep `SKILL.md` as its
  required entrypoint and evolve `references/`, `scripts/`, `assets/`, or
  `agents/openai.yaml` when those resources make the behavior more reliable.
- Keep detailed knowledge in references, repeatable deterministic work in
  scripts, and output material in assets. Ensure `SKILL.md` tells the agent
  when to read or invoke each bundled resource.
- Keep memory concise and actionable when memory evolution is enabled.
- Preserve unrelated behavior and do not encode benchmark-specific answers.
- Inspect existing files before editing and verify the final diff.
- Do not modify the evaluator, mechanism, archive, task partitions,
  credentials, endpoints, model selection, or resource limits.
"""


def _write_json(path: Path, payload: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n")


def _safe_usage(usage: object) -> dict[str, Any]:
    if not isinstance(usage, dict):
        return {"usd": 0}
    normalized = dict(usage)
    usd = normalized.get("usd", 0)
    normalized["usd"] = usd if isinstance(usd, (int, float)) and not isinstance(usd, bool) else 0
    return normalized


def _positive_int(value: object, default: int) -> int:
    try:
        return max(1, int(value))
    except (TypeError, ValueError):
        return default


def _enabled(config: dict[str, Any], key: str, default: bool) -> bool:
    value = config.get(key, default)
    if not isinstance(value, bool):
        raise ValueError(f"{key} must be a boolean")
    return value


def _relative_path(checkout: Path, value: object, default: str) -> tuple[Path, str]:
    relative = Path(str(value or default))
    if relative.is_absolute() or ".." in relative.parts:
        raise ValueError(f"A-Evolve workspace path must be checkout-relative: {relative}")
    resolved = (checkout / relative).resolve()
    root = checkout.resolve()
    if root not in resolved.parents:
        raise ValueError(f"A-Evolve workspace path escaped the checkout: {relative}")
    return resolved, relative.as_posix()


def _read_json(path: Path) -> object:
    try:
        return json.loads(path.read_text())
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None


def _case_feedback(case: dict[str, Any], limit: int) -> str:
    verifier = str(case.get("verifier_output") or "").strip()
    exception = case.get("exception")
    if isinstance(exception, dict):
        exception_text = ": ".join(
            str(value).strip() for value in (exception.get("type"), exception.get("message")) if value
        )
    else:
        exception_text = ""
    text = verifier or exception_text or str(case.get("outcome") or "unknown")
    return text[:limit]


def _prior_case_paths(ctx: OperatorContext, prior_count: int) -> list[Path]:
    if prior_count <= 0:
        return []
    parent = str(ctx.parent or "").strip()
    if parent:
        try:
            rows = rows_by_genid(ctx.workspace)
        except (OSError, KeyError, TypeError, ValueError, json.JSONDecodeError):
            rows = {}
        lineage_paths: list[Path] = []
        seen_ids: set[str] = set()
        while parent and parent not in seen_ids and len(lineage_paths) < prior_count:
            seen_ids.add(parent)
            if re.fullmatch(r"[A-Za-z0-9_.-]+", parent):
                candidate = ctx.workspace / "runs" / f"gen-{parent}" / "rollout" / "cases.json"
                if candidate.is_file():
                    lineage_paths.append(candidate)
            row = rows.get(parent) or {}
            parent = str(row.get("parent") or "").strip()
        return list(reversed(lineage_paths))

    history = _read_json(ctx.run_dir / "feedback" / "evidence" / "history.json")
    prior_ids = (
        [
            str(row.get("genid"))
            for row in history
            if isinstance(row, dict)
            and row.get("genid") is not None
            and re.fullmatch(r"[A-Za-z0-9_.-]+", str(row.get("genid")))
        ]
        if isinstance(history, list)
        else []
    )
    return [ctx.workspace / "runs" / f"gen-{genid}" / "rollout" / "cases.json" for genid in prior_ids[-prior_count:]]


def _case_summaries(ctx: OperatorContext) -> list[dict[str, Any]]:
    history_cycles = _positive_int(ctx.config.get("history_cycles"), 2)
    maximum = _positive_int(ctx.config.get("max_observations"), 30)
    feedback_limit = _positive_int(ctx.config.get("feedback_chars"), 300)
    prior_count = max(history_cycles - 1, 0)
    case_paths = _prior_case_paths(ctx, prior_count)
    case_paths.append(ctx.run_dir / "rollout" / "cases.json")
    cases: list[dict[str, Any]] = []
    seen: set[Path] = set()
    for path in case_paths:
        resolved = path.resolve()
        if resolved in seen:
            continue
        seen.add(resolved)
        payload = _read_json(path)
        if isinstance(payload, list):
            cases.extend(case for case in payload if isinstance(case, dict))
    return [
        {
            "task_id": case.get("task_name") or case.get("trial_name") or "",
            "success": case.get("outcome") == "passed",
            "score": case.get("reward") if isinstance(case.get("reward"), (int, float)) else 0.0,
            "feedback": _case_feedback(case, feedback_limit),
        }
        for case in cases[-maximum:]
    ]


def _skills(skills_dir: Path) -> list[str]:
    if not skills_dir.is_dir():
        return []
    return sorted(
        path.name
        for path in skills_dir.iterdir()
        if path.is_dir() and not path.name.startswith("_") and (path / "SKILL.md").is_file()
    )


def _read_draft_dir(drafts_dir: Path, *, source: str) -> list[dict[str, str]]:
    if not drafts_dir.is_dir() or drafts_dir.is_symlink():
        return []
    items: list[dict[str, str]] = []
    for path in sorted(drafts_dir.glob("*.md")):
        if not path.is_file() or path.is_symlink():
            continue
        try:
            content = path.read_text(encoding="utf-8", errors="replace")[:1000]
        except OSError:
            continue
        items.append({"name": path.stem, "source": source, "content": content})
    return items


def _drafts(skills_dir: Path, run_dir: Path | None = None) -> list[dict[str, str]]:
    drafts: list[dict[str, str]] = []
    if run_dir is not None:
        drafts.extend(_read_draft_dir(run_dir / "rollout" / "skill-drafts", source="rollout"))
    drafts.extend(_read_draft_dir(skills_dir / "_drafts", source="workspace"))
    return drafts


def _draft_section(drafts: list[dict[str, str]]) -> str:
    if not drafts:
        return "No draft skills this batch."
    blocks: list[str] = []
    for draft in drafts:
        source_tag = " (from train rollout)" if draft.get("source") == "rollout" else ""
        blocks.append(f"#### Draft: {draft['name']}{source_tag}\n```markdown\n{draft['content']}\n```")
    return "\n\n".join(blocks)


def _layer_status(config: dict[str, Any], key: str, default: bool) -> str:
    return "enabled" if _enabled(config, key, default) else "disabled"


def _required_placeholders(config: dict[str, Any], prompt_relative: str) -> list[str]:
    values = config.get("required_placeholders")
    if values is None:
        values = ["{{ instruction }}"] if Path(prompt_relative).name == "prompt.md" else []
    if not isinstance(values, list) or not all(isinstance(value, str) and value for value in values):
        raise ValueError("required_placeholders must be a list of non-empty strings")
    return list(values)


def _placeholder_rule(config: dict[str, Any], prompt_relative: str) -> str:
    values = _required_placeholders(config, prompt_relative)
    if not values:
        return ""
    if values == ["{{ instruction }}"]:
        return f"- Preserve the `{{{{ instruction }}}}` placeholder in `{prompt_relative}`."
    rendered = ", ".join(f"`{value}`" for value in values)
    return f"- Preserve these literal template expressions in `{prompt_relative}`: {rendered}."


def _instructions(
    config: dict[str, Any],
    template_rule: str,
    *,
    trajectory_only: bool = False,
    enforce_layer_scope: bool = False,
) -> str:
    instructions = (
        [
            "Analyze the behavior-only trajectory summaries and proxy judge verdicts before editing; do not search "
            "for evaluator labels or test feedback.",
            "Sort tasks by proxy score, prioritize likely failures, and group recurring categories and failure "
            "reasons. Make one coherent, transferable change only when supported by the behavioral evidence.",
        ]
        if trajectory_only
        else [
            "Review the analyze-operator feedback and task summaries before editing; inspect the complete evidence files "
            "when the inline view is truncated or a claim needs verification.",
            "Make one coherent change within the enabled workspace layers when supported by the evidence."
            if enforce_layer_scope
            else "Make one coherent change anywhere inside the mutable surface when supported by the evidence.",
        ]
    )
    if _enabled(config, "evolve_skills", True):
        instructions.append(
            "Critically verify draft skills against the observed task outcomes: refine into a real skill, "
            "merge with an existing skill, or discard."
            if not trajectory_only
            else "Review draft skills: refine into a real skill, merge with an existing skill, or discard."
        )
        instructions.append("Update current skills only when supported by the observations.")
    if _enabled(config, "evolve_prompts", True):
        instructions.append("Update the runtime prompt only with concise, transferable instructions.")
    if _enabled(config, "evolve_memory", True):
        instructions.append(
            "Add or prune long-term memory as top-level `*.jsonl` files (one JSON object per line) "
            "only when the lesson should apply across tasks."
        )
    if enforce_layer_scope:
        instructions.append(
            "Modify ONLY files inside enabled evolution layers; edits to code or disabled layers, "
            "missing prompt placeholders, malformed SKILL.md YAML frontmatter, or invalid memory JSONL "
            "will be automatically rejected before Gate."
        )
    else:
        instructions.append(
            "Do not add standalone files to a disabled context layer unless the same change wires them into runtime."
        )
    instructions.extend(
        [
            "Inspect files with your filesystem tools before writing.",
            "Verify changes with `git diff` and run proportionate checks.",
        ]
    )
    if template_rule:
        instructions.append(template_rule.removeprefix("- "))
    return "\n".join(f"{index}. {instruction}" for index, instruction in enumerate(instructions, 1))


def _selected_analyze_operator(ctx: OperatorContext) -> str:
    for path in (
        ctx.run_dir / "analyze" / "evidence" / "manifest.json",
        ctx.run_dir / "feedback" / "evidence" / "manifest.json",
    ):
        payload = _read_json(path)
        if isinstance(payload, dict) and payload.get("analyze_operator"):
            return str(payload["analyze_operator"])
    return ""


def _selected_case_count(ctx: OperatorContext) -> int:
    for path in (
        ctx.run_dir / "analyze" / "evidence" / "manifest.json",
        ctx.run_dir / "feedback" / "evidence" / "manifest.json",
    ):
        payload = _read_json(path)
        if isinstance(payload, dict):
            cases = payload.get("cases")
            if isinstance(cases, int) and not isinstance(cases, bool) and cases >= 0:
                return cases
    return 0


def _trajectory_only_evidence(observation: str, ctx: OperatorContext) -> str:
    for path in (
        ctx.run_dir / "feedback" / "evidence" / "selected.md",
        ctx.run_dir / "analyze" / "evidence" / "selected.md",
    ):
        try:
            selected = path.read_text().strip()
        except OSError:
            continue
        if selected:
            break
    else:
        selected = observation.strip() or "(No behavior-only trajectory evidence was produced.)"
    limit = _positive_int(ctx.config.get("evidence_chars"), DEFAULT_INLINE_EVIDENCE_CHARS)
    if len(selected) <= limit:
        return selected
    return selected[:limit] + f"\n...[behavior evidence truncated {len(selected) - limit} chars]..."


def _evidence_section(observation: str, ctx: OperatorContext, *, trajectory_only: bool = False) -> str:
    if trajectory_only:
        return _trajectory_only_evidence(observation, ctx)
    relative_run = Path("runs") / f"gen-{ctx.genid}"
    feedback_root = relative_run / "feedback"
    raw_root = relative_run / "analyze" / "evidence"
    feedback = load_feedback(ctx.run_dir, fallback=observation).strip()
    if not feedback:
        feedback = "(No analyze-operator feedback was produced for this generation.)"
    limit = _positive_int(ctx.config.get("evidence_chars"), DEFAULT_INLINE_EVIDENCE_CHARS)
    marker = f"\n\n[inline evidence truncated; inspect the complete feedback bundle at `{feedback_root.as_posix()}/`]"
    if len(feedback) > limit:
        feedback = feedback[: max(limit - len(marker), 0)] + marker
    return (
        "### Analyze-Operator Feedback\n\n"
        f"{feedback}\n\n"
        f"- Complete feedback bundle: `{feedback_root.as_posix()}/`\n"
        f"- Selected evidence: `{(feedback_root / 'evidence' / 'selected.md').as_posix()}`\n"
        f"- Raw trace evidence: `{raw_root.as_posix()}/`"
    )


def build_prompt(
    checkout: Path,
    ctx: OperatorContext,
    observation: str = "",
) -> tuple[str, dict[str, Any]]:
    prompt_path, prompt_relative = _relative_path(checkout, ctx.config.get("prompt_path"), "target/prompts/system.md")
    if not prompt_path.is_file():
        raise ValueError(f"A-Evolve prompt_path must reference an existing file: {prompt_relative}")
    skills_dir, skills_relative = _relative_path(checkout, ctx.config.get("skills_dir"), "target/skills")
    memory_dir, memory_relative = _relative_path(checkout, ctx.config.get("memory_dir"), "target/memory")
    trajectory_only = _selected_analyze_operator(ctx) == TRAJECTORY_ONLY_OPERATOR
    summaries = [] if trajectory_only else _case_summaries(ctx)
    tasks_analyzed = _selected_case_count(ctx) if trajectory_only else len(summaries)
    evolve_prompts = _enabled(ctx.config, "evolve_prompts", True)
    evolve_skills = _enabled(ctx.config, "evolve_skills", True)
    evolve_memory = _enabled(ctx.config, "evolve_memory", True)
    enforce_layer_scope = _enabled(ctx.config, "enforce_layer_scope", False)
    drafts = _drafts(skills_dir, ctx.run_dir) if evolve_skills else []
    skill_names = _skills(skills_dir)
    required_placeholders = _required_placeholders(ctx.config, prompt_relative)
    template_rule = _placeholder_rule(ctx.config, prompt_relative)
    experiment = Path("/app/task/workspace") if runner_name(ctx) == "harbor" else ctx.workspace
    layer_boundary_note = (
        "Layer scope enforcement is active: edits outside enabled layers will be rejected before Gate."
        if enforce_layer_scope
        else "These switches control which reusable context stores A-Evolve should manage; they are not filesystem permissions."
    )
    prompt = (
        f"{AEVOLVE_SYSTEM_PROMPT.rstrip()}\n\n"
        f"## Evolution Cycle #{ctx.genid}\n\n"
        f"### Workspace Layout\n"
        f"- Runtime prompt/config: `{prompt_relative}`\n"
        f"- Reusable skill directories: `{skills_relative}/*/` (required entrypoint: `SKILL.md`)\n"
        f"- Draft skills: `{skills_relative}/_drafts/*.md` (plus any batch drafts shown below)\n"
        f"- Memory: `{memory_relative}/*.jsonl` (top-level JSONL files, one JSON object per line)\n\n"
        f"{workspace_contract(checkout, ctx.config)}\n\n"
        "### Managed Evolution Layers\n"
        f"- Prompt evolution: {_layer_status(ctx.config, 'evolve_prompts', True)}\n"
        f"- Skills evolution: {_layer_status(ctx.config, 'evolve_skills', True)}\n"
        f"- Memory evolution: {_layer_status(ctx.config, 'evolve_memory', True)}\n"
        f"{layer_boundary_note}\n\n"
        + (
            f"{_evidence_section(observation, ctx, trajectory_only=True)}\n\n"
            if trajectory_only
            else (
                f"### Task Summaries (last {ctx.config.get('history_cycles', 2)} cycles, at most "
                f"{ctx.config.get('max_observations', 30)})\n```json\n"
                f"{json.dumps(summaries, indent=2, sort_keys=True)}\n```\n\n"
                f"{_evidence_section(observation, ctx)}\n\n"
            )
        )
        + f"### Draft Skills\n{_draft_section(drafts)}\n\n"
        f"### Current Skills ({len(skill_names)})\n"
        f"{chr(10).join(f'- {name}' for name in skill_names) if skill_names else 'No skills yet.'}\n\n"
        f"{render_artifact_guidance(ctx, experiment)}\n\n"
        f"### Instructions\n"
        f"{_instructions(ctx.config, template_rule, trajectory_only=trajectory_only, enforce_layer_scope=enforce_layer_scope)}\n\n"
        "Edit the candidate checkout directly. Do not merely print a patch. When done, summarize what you changed and why.\n"
    )
    return prompt, {
        "summaries": summaries,
        "tasks_analyzed": tasks_analyzed,
        "drafts": drafts,
        "skills_before": skill_names,
        "prompt_path": prompt_path,
        "prompt_relative": prompt_relative,
        "skills_dir": skills_dir,
        "skills_relative": skills_relative,
        "memory_dir": memory_dir,
        "memory_relative": memory_relative,
        "evolve_prompts": evolve_prompts,
        "evolve_skills": evolve_skills,
        "evolve_memory": evolve_memory,
        "enforce_layer_scope": enforce_layer_scope,
        "required_placeholders": required_placeholders,
        "trajectory_only": trajectory_only,
    }


def _clear_drafts(skills_dir: Path) -> None:
    drafts_dir = skills_dir / "_drafts"
    if drafts_dir.is_dir() and not drafts_dir.is_symlink():
        for path in drafts_dir.glob("*.md"):
            if path.is_file() and not path.is_symlink():
                path.unlink()


def _expand_changed_files(checkout: Path, changed_paths: list[str]) -> list[str]:
    expanded: list[str] = []
    seen: set[str] = set()
    for entry in changed_paths:
        normalized = Path(entry.rstrip("/")).as_posix()
        full = checkout / normalized
        if full.is_dir() and not full.is_symlink():
            for child in sorted(full.rglob("*")):
                if child.is_file() or child.is_symlink():
                    rel = child.relative_to(checkout).as_posix()
                    if rel not in seen:
                        seen.add(rel)
                        expanded.append(rel)
        elif normalized not in seen:
            seen.add(normalized)
            expanded.append(normalized)
    return expanded


def _validate_skill_md(skill_md: Path, display_path: str) -> list[str]:
    try:
        text = skill_md.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        return [f"{display_path}: unreadable UTF-8 skill entrypoint ({exc})"]
    if not text.startswith("---"):
        return []
    parts = text.split("---", 2)
    if len(parts) != 3:
        return [f"{display_path}: unclosed YAML frontmatter"]
    try:
        metadata = yaml.safe_load(parts[1])
    except yaml.YAMLError as exc:
        return [f"{display_path}: invalid YAML frontmatter ({exc})"]
    if metadata is not None and not isinstance(metadata, dict):
        return [f"{display_path}: skill frontmatter must be a mapping"]
    return []


def _validate_memory_jsonl(memory_file: Path, display_path: str) -> list[str]:
    try:
        text = memory_file.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        return [f"{display_path}: unreadable UTF-8 memory file ({exc})"]
    errors: list[str] = []
    for line_number, line in enumerate(text.splitlines(), 1):
        if not line.strip():
            continue
        try:
            entry = json.loads(line)
        except json.JSONDecodeError as exc:
            errors.append(f"{display_path}:{line_number}: invalid JSON ({exc.msg})")
            break
        if not isinstance(entry, dict):
            errors.append(f"{display_path}:{line_number}: memory entry must be a JSON object")
            break
    return errors


def _validate_layer_scope(
    checkout: Path,
    changed_paths: list[str],
    state: dict[str, Any],
) -> dict[str, Any]:
    enforced = bool(state["enforce_layer_scope"])
    prompt_relative: str = state["prompt_relative"]
    skills_relative: str = state["skills_relative"]
    memory_relative: str = state["memory_relative"]
    evolve_prompts = bool(state["evolve_prompts"])
    evolve_skills = bool(state["evolve_skills"])
    evolve_memory = bool(state["evolve_memory"])
    enabled_layers = [
        name
        for name, enabled in (
            ("prompts", evolve_prompts),
            ("skills", evolve_skills),
            ("memory", evolve_memory),
        )
        if enabled
    ]
    if not enforced:
        return {
            "enforced": False,
            "ok": True,
            "enabled_layers": enabled_layers,
            "out_of_scope": [],
            "format_errors": [],
        }

    out_of_scope: list[str] = []
    for entry in changed_paths:
        normalized = Path(entry.rstrip("/")).as_posix()
        allowed = (
            (evolve_prompts and normalized == prompt_relative)
            or (evolve_skills and (normalized == skills_relative or normalized.startswith(f"{skills_relative}/")))
            or (evolve_memory and (normalized == memory_relative or normalized.startswith(f"{memory_relative}/")))
        )
        if not allowed:
            out_of_scope.append(entry)

    touched_files = _expand_changed_files(checkout, changed_paths)
    format_errors: list[str] = []

    if evolve_prompts and prompt_relative in touched_files:
        prompt_path: Path = state["prompt_path"]
        if not prompt_path.is_file():
            format_errors.append(f"{prompt_relative}: required prompt file was removed")
        else:
            try:
                prompt_text = prompt_path.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError) as exc:
                format_errors.append(f"{prompt_relative}: unreadable UTF-8 prompt file ({exc})")
            else:
                for placeholder in state["required_placeholders"]:
                    if placeholder not in prompt_text:
                        format_errors.append(f"{prompt_relative}: missing required placeholder {placeholder!r}")

    if evolve_skills:
        skills_prefix = f"{skills_relative}/"
        touched_skills: set[str] = set()
        for rel in touched_files:
            if not rel.startswith(skills_prefix):
                continue
            remainder = rel[len(skills_prefix) :]
            parts = remainder.split("/", 1)
            skill_name = parts[0]
            if skill_name and not skill_name.startswith("_") and len(parts) == 2:
                touched_skills.add(skill_name)
        skills_dir: Path = state["skills_dir"]
        for skill_name in sorted(touched_skills):
            skill_dir = skills_dir / skill_name
            if not skill_dir.is_dir():
                continue
            skill_md = skill_dir / "SKILL.md"
            display = f"{skills_relative}/{skill_name}/SKILL.md"
            if not skill_md.is_file():
                format_errors.append(f"{skills_relative}/{skill_name}: missing required SKILL.md entrypoint")
            else:
                format_errors.extend(_validate_skill_md(skill_md, display))

    if evolve_memory:
        memory_prefix = f"{memory_relative}/"
        for rel in touched_files:
            if not rel.startswith(memory_prefix):
                continue
            memory_file = checkout / rel
            if not memory_file.is_file():
                continue
            remainder = rel[len(memory_prefix) :]
            if "/" in remainder or not remainder.endswith(".jsonl"):
                format_errors.append(
                    f"{rel}: memory files must be top-level *.jsonl files under {memory_relative}/ "
                    "(non-.jsonl and nested files are ignored by runtime)"
                )
                continue
            format_errors.extend(_validate_memory_jsonl(memory_file, rel))

    return {
        "enforced": True,
        "ok": not out_of_scope and not format_errors,
        "enabled_layers": enabled_layers,
        "out_of_scope": out_of_scope,
        "format_errors": format_errors,
    }


class AEvolveMutate(MutateOperator):
    def mutate(self, checkout: Path, observation: str, ctx: OperatorContext) -> MutateResult:
        parent_ref = patch_parent_ref(checkout, ctx)
        out = ctx.run_dir / "mutate"
        out.mkdir(parents=True, exist_ok=True)
        prompt, state = build_prompt(checkout, ctx, observation)
        if state["trajectory_only"]:
            ctx.config["trajectory_only"] = True
        (out / "prompt.md").write_text(prompt)
        try:
            agent_run = run_agent(checkout, prompt, ctx)
        except AgentCommandError as exc:
            (out / "output.txt").write_text(exc.output)
            _write_json(out / "usage.json", _safe_usage(exc.usage))
            raise SystemExit(exc.returncode)

        if state["evolve_skills"]:
            _clear_drafts(state["skills_dir"])
        skills_before = state["skills_before"]
        skills_after = _skills(state["skills_dir"])
        added = sorted(set(skills_after) - set(skills_before))
        removed = sorted(set(skills_before) - set(skills_after))
        patch = create_candidate_patch(
            checkout=checkout,
            parent_ref=parent_ref,
            surface=load_surface_policy(checkout),
            repair=False,
        )
        scope_report = _validate_layer_scope(checkout, patch.changed_paths, state)
        usage = _safe_usage(agent_run.usage)
        report = {
            "evo_number": ctx.genid,
            "tasks_analyzed": state["tasks_analyzed"],
            "drafts_reviewed": len(state["drafts"]),
            "skills_before": len(skills_before),
            "skills_after": len(skills_after),
            "new_skills": len(added),
            "skills_added": added,
            "skills_removed": removed,
            "mutated": bool(patch.changed_paths),
            "usage": usage,
        }
        notes = [
            "operator: aevolve",
            f"runner: {runner_name(ctx)}",
            f"tasks-analyzed: {report['tasks_analyzed']}",
            f"drafts-reviewed: {report['drafts_reviewed']}",
            f"new-skills: {report['new_skills']}",
            "written-by: operators/mutate.py",
            *(["layer-scope: " + ("ok" if scope_report["ok"] else "rejected")] if scope_report["enforced"] else []),
            *patch.notes,
        ]
        (out / "model_patch.diff").write_text(patch.diff)
        (out / "patch.diff").write_text(patch.diff)
        (out / "output.txt").write_text(agent_run.output)
        (out / "rationale.md").write_text("\n".join(notes) + "\n")
        _write_json(out / "aevolve-report.json", report)
        _write_json(out / "changed.json", patch.changed_paths)
        _write_json(out / "surface-check.json", patch.surface_report)
        _write_json(out / "scope-check.json", scope_report)
        _write_json(out / "usage.json", usage)
        if not scope_report["ok"]:
            reasons: list[str] = []
            if scope_report["out_of_scope"]:
                reasons.append("out-of-scope paths: " + ", ".join(scope_report["out_of_scope"]))
            if scope_report["format_errors"]:
                reasons.append("format errors: " + "; ".join(scope_report["format_errors"]))
            raise SystemExit("A-Evolve layer scope violation: " + " | ".join(reasons))
        return MutateResult(changed=patch.changed_paths, notes=notes, usage=usage)


if __name__ == "__main__":
    sdk.main(AEvolveMutate, config_schema=CONFIG)
