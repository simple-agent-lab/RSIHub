"""AHE strategy: turn current evidence into one testable harness change."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

from evolve.agent import AgentCommandError
from evolve.archive import archive_path, merged_rows
from evolve.frozen import sdk
from evolve.frozen.config import string
from evolve.frozen.interfaces import MutateOperator, MutateResult, OperatorContext
from evolve.patching import create_candidate_patch, load_surface_policy, patch_parent_ref
from library._shared.artifacts import render_artifact_guidance
from library._shared.runners import run_agent, runner_name
from library.mutate._config import WORKSPACE_CONFIG
from library.mutate._support.workspace import workspace_contract

MANIFEST_START = "<AHE_CHANGE_MANIFEST>"
MANIFEST_END = "</AHE_CHANGE_MANIFEST>"
MANIFEST_FILE = Path("target/.ahe-change-manifest.json")
CONFIG = WORKSPACE_CONFIG.extend(
    {
        "prompt_path": string(),
        "skills_dir": string(),
        "memory_dir": string(),
        "auto_rollback": string(
            choices=("off", "on_regression"),
            description="Deterministically roll back target/ to the best prior baseline before mutating on regression.",
        ),
        "manifest_policy": string(
            choices=("strict", "best_effort"),
            description="Whether a missing/malformed change manifest fails the generation ('strict') or preserves the patch ('best_effort').",
        ),
    }
)


AHE_PROMPT = """# Agentic Harness Engineering

Improve the configured candidate harness; do not solve a benchmark task directly.
Optimize pass@1. Treat debugger reports as evidence, not proof. Follow the
workspace contract and make changes only within the declared mutable surface.

For this generation:
1. Read the debugger overview and relevant task details first.
2. Read change_evaluation.json and the previous change context.
3. Decide KEEP, REVISE, or ROLLBACK + PIVOT before editing.
4. Cite specific debugger tasks and distinguish evidence from causal inference.
5. Identify the active execution path, then choose the harness component matching the root cause.
6. If the same failure survived repeated changes at one component, pivot levels.
7. Make one coherent change within the declared mutable surface and run proportionate checks.
8. Write one official-style change manifest to the required control file.

Files on the active execution path become the deployed benchmark-solving harness.
Evolution artifacts and instructions in this prompt are not available inside benchmark episodes.
If you edit a runtime prompt, include only instructions usable by the benchmark-solving agent.
Do not copy this evolution workflow, evidence
paths, KEEP/REVISE/ROLLBACK decisions, or manifest requirements into runtime files.
Do not refer to debuggers or other evolution-only context in runtime prompts.
Determine the execution path from the supplied workspace contract and evaluator configuration;
do not assume an agent class, configuration name, or repository layout.

Current debugger reports evaluate the selected parent. The new edit will be
evaluated by the next loop. Do not edit the Harbor adapter, evaluator, mechanism,
archive, workspace configuration, task partitions, model selection, credentials,
endpoints, or resource limits.
"""

CODEX_AHE_PROMPT = """# Agentic Harness Engineering

Improve the Codex harness under `target/`; do not solve a benchmark task
directly. Optimize pass@1. Treat debugger reports as evidence, not proof.

For this generation:
1. Read the debugger overview and relevant task details first.
2. Read change_evaluation.json and the previous change context.
3. Decide KEEP, REVISE, or ROLLBACK + PIVOT before editing.
4. Cite specific debugger tasks and distinguish evidence from causal inference.
5. Choose the harness component matching the root cause.
6. If the same failure survived repeated changes at one component, pivot levels.
7. Make one coherent target/** change and run proportionate checks.
8. Write one official-style change manifest to the required control file.

Files under `target/` become the deployed benchmark-solving harness. The
evolvable surface includes the runtime prompt, skills, Codex configuration, and
the local plugin under `target/plugins/`, including lifecycle hooks.
Evolution artifacts and instructions in this prompt are not available inside
benchmark episodes. If you edit runtime instructions or hook-provided context,
include only guidance usable by the benchmark-solving agent. Do not copy this
evolution workflow, evidence paths, KEEP/REVISE/ROLLBACK decisions, or manifest
requirements into target files. Do not refer to debuggers or other
evolution-only context in target runtime prompts, skills, or plugin output.
Canonical evaluation runs `target.agent:HarborAgent`, installs the candidate
plugin into a temporary Codex home, and invokes the pinned Codex CLI. Make
changes on that execution path.

Current debugger reports evaluate the selected parent. The new edit will be
evaluated by the next loop. Do not edit the evaluator, mechanism, archive,
workspace configuration, task partitions, model selection, credentials,
endpoints, or resource limits.
"""

MANIFEST_TEMPLATE = {
    "iteration": 1,
    "changes": [
        {
            "id": "chg-1",
            "type": "new|improvement|rollback",
            "description": "what changed and why",
            "files": ["target/path.py"],
            "failure_pattern": "failure class addressed",
            "predicted_fixes": ["task-name"],
            "risk_tasks": [],
            "constraint_level": "middleware|tool_impl|tool_desc|skill|prompt|plugin|hook",
            "why_this_component": "why this component level fits the root cause",
        }
    ],
}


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


def _required_text(path: Path, label: str) -> str:
    try:
        text = path.read_text().strip()
    except OSError as exc:
        raise RuntimeError(f"missing {label}: {path}") from exc
    if not text:
        raise RuntimeError(f"empty {label}: {path}")
    return text


def _prior_change_context(ctx: OperatorContext) -> str:
    if ctx.parent in (None, "0"):
        return "No prior change context (baseline generation)."
    root = ctx.workspace / "runs" / f"gen-{ctx.parent}" / "mutate"
    sections = []
    for name in ("change_manifest.json", "output.txt", "changed.json", "patch.diff"):
        path = root / name
        try:
            content = path.read_text().strip()
        except OSError:
            continue
        if content:
            sections.append(f"## {name}\n\n{content[:20000]}")
    return "\n\n".join(sections) or "No prior change artifacts were preserved."


def _overview(ctx: OperatorContext) -> str:
    return _required_text(
        ctx.run_dir / "analyze" / "analysis" / "overview.md",
        "AHE debugger overview",
    )


def _evidence_paths(ctx: OperatorContext) -> str:
    root = f"runs/gen-{ctx.genid}"
    return "\n".join(
        [
            f"- Per-task details: `{root}/analyze/analysis/detail/`",
            f"- Bounded cases: `{root}/analyze/evidence/cases.jsonl`",
            f"- Raw rollout artifacts: `{root}/rollout/`",
        ]
    )


def _recent_archive(ctx: OperatorContext) -> str:
    path = ctx.workspace / "archive.jsonl"
    if not path.is_file():
        return "(archive not created yet)"
    return "\n".join(path.read_text().splitlines()[-20:])


def _extract_manifest(output: str, genid: str) -> dict[str, Any]:
    starts = [match.start() for match in re.finditer(re.escape(MANIFEST_START), output)]
    ends = [match.start() for match in re.finditer(re.escape(MANIFEST_END), output)]
    if len(starts) != 1 or len(ends) != 1 or ends[0] <= starts[0]:
        raise ValueError("mutate output must contain exactly one AHE manifest block")
    raw = output[starts[0] + len(MANIFEST_START) : ends[0]].strip()
    payload = json.loads(raw)
    if not isinstance(payload, dict):
        raise ValueError("AHE manifest must be a JSON object")
    if str(payload.get("iteration")) != genid:
        raise ValueError("AHE manifest iteration does not match operator context")
    if not isinstance(payload.get("changes"), list) or not payload["changes"]:
        raise ValueError("AHE manifest changes must be a nonempty list")
    return payload


def _read_manifest_file(checkout: Path, genid: str) -> dict[str, Any]:
    path = checkout / MANIFEST_FILE
    try:
        raw = path.read_text()
    except OSError as exc:
        raise ValueError(f"mutate operator must write the AHE manifest file: {MANIFEST_FILE}") from exc
    finally:
        path.unlink(missing_ok=True)
    return _extract_manifest(f"{MANIFEST_START}\n{raw}\n{MANIFEST_END}", genid)


def _read_json_dict(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    return payload if isinstance(payload, dict) else None


def _git_bytes(repo: Path, *args: str) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, check=False)


def _git_repo_for_ref(checkout: Path, workspace: Path, ref: str) -> Path | None:
    for candidate in (checkout, workspace):
        if not candidate.exists():
            continue
        check = _git_bytes(candidate, "rev-parse", "--verify", f"{ref}^{{commit}}")
        if check.returncode == 0:
            return candidate
    return None


def _restore_target_from_ref(repo: Path, checkout: Path, ref: str) -> list[str]:
    """Deterministically synchronize checkout/target/ to match git ref's target/ tree."""
    ls_res = _git_bytes(repo, "ls-tree", "-r", "-z", ref, "--", "target")
    if ls_res.returncode != 0:
        raise RuntimeError(f"failed to list target/ tree from {ref}: {ls_res.stderr.decode(errors='replace')}")
    blobs: dict[str, str] = {}
    for entry in ls_res.stdout.split(b"\x00"):
        if not entry:
            continue
        header, _, path_bytes = entry.partition(b"\t")
        parts = header.decode("utf-8", errors="replace").split()
        if len(parts) < 3 or not path_bytes:
            continue
        rel = path_bytes.decode("utf-8")
        if rel == "target" or rel.startswith("target/"):
            blobs[rel] = parts[0]

    target_root = checkout / "target"
    if target_root.is_dir():
        for existing in sorted(target_root.rglob("*"), reverse=True):
            rel = existing.relative_to(checkout).as_posix()
            if existing.is_file() or existing.is_symlink():
                if rel not in blobs:
                    existing.unlink()
            elif existing.is_dir() and not any(existing.iterdir()):
                existing.rmdir()

    restored: list[str] = []
    for rel, mode in sorted(blobs.items()):
        show_res = _git_bytes(repo, "show", f"{ref}:{rel}")
        if show_res.returncode != 0:
            raise RuntimeError(f"failed to read {ref}:{rel}: {show_res.stderr.decode(errors='replace')}")
        dest = checkout / rel
        if dest.is_dir():
            shutil.rmtree(dest)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(show_res.stdout)
        dest.chmod(0o755 if mode == "100755" else 0o644)
        restored.append(rel)
    return restored


def _find_parent_in_archive(workspace: Path, genid: str) -> str | None:
    arch = archive_path(workspace)
    if not arch.is_file():
        return None
    for row in merged_rows(arch):
        if str(row.get("genid") or "") == str(genid):
            parent = row.get("parent")
            if parent is not None and str(parent).strip() and str(parent).strip() != str(genid):
                return str(parent).strip()
    return None


def _maybe_auto_rollback(checkout: Path, ctx: OperatorContext) -> dict[str, Any] | None:
    if ctx.config.get("auto_rollback") != "on_regression" or ctx.parent in (None, "0"):
        return None
    analysis_dir = ctx.run_dir / "analyze" / "analysis"
    change_eval = _read_json_dict(analysis_dir / "change_evaluation.json")
    if not isinstance(change_eval, dict) or change_eval.get("status") != "evaluated":
        return None
    history = _read_json_dict(analysis_dir / "history_analysis.json")

    transitions = change_eval.get("transitions") if isinstance(change_eval.get("transitions"), dict) else {}
    net_info = change_eval.get("net_transitions")
    if isinstance(net_info, dict) and isinstance(net_info.get("net_delta"), int):
        f2p = int(net_info.get("fail_to_pass", 0))
        p2f = int(net_info.get("pass_to_fail", 0))
        net_delta = int(net_info["net_delta"])
    else:
        f2p = sum(val == "fail_to_pass" for val in transitions.values())
        p2f = sum(val == "pass_to_fail" for val in transitions.values())
        net_delta = f2p - p2f

    evaluations = change_eval.get("change_evaluations")
    has_harmful = bool(change_eval.get("has_harmful_change")) or (
        isinstance(evaluations, list)
        and any(isinstance(item, dict) and item.get("verdict") == "HARMFUL" for item in evaluations)
    )
    unattributed = change_eval.get("unattributed_regressions")
    unattributed_list = [str(item) for item in unattributed] if isinstance(unattributed, list) else []

    reasons: list[str] = []
    if net_delta < 0:
        reasons.append(f"net_delta={net_delta} (fail_to_pass={f2p}, pass_to_fail={p2f})")
    if has_harmful:
        reasons.append("change_evaluation contains HARMFUL verdict")
    if unattributed_list and net_delta <= 0:
        reasons.append(f"unattributed_regressions={len(unattributed_list)} with net_delta={net_delta}")
    if not reasons:
        return None

    to_base: str | None = None
    base_rollout_genid: str | None = None
    best_ever = (history or {}).get("best_ever") or change_eval.get("best_ever")
    if isinstance(best_ever, dict) and best_ever.get("genid") is not None:
        candidate = str(best_ever["genid"]).strip()
        if candidate and candidate != str(ctx.parent):
            to_base = candidate
            if best_ever.get("rollout_genid") is not None:
                base_rollout_genid = str(best_ever["rollout_genid"]).strip() or None
    if to_base is None and change_eval.get("baseline_genid"):
        candidate = str(change_eval["baseline_genid"]).strip()
        if candidate and candidate != str(ctx.parent):
            to_base = candidate
            if change_eval.get("baseline_rollout_genid"):
                base_rollout_genid = str(change_eval["baseline_rollout_genid"]).strip() or None
    if to_base is None:
        to_base = _find_parent_in_archive(ctx.workspace, str(ctx.parent)) or "0"
    if to_base == str(ctx.parent):
        return None

    ref = f"gen/{to_base}"
    repo = _git_repo_for_ref(checkout, ctx.workspace, ref)
    if repo is None:
        return None
    restored_files = _restore_target_from_ref(repo, checkout, ref)
    payload = {
        "rolled_back": True,
        "from_parent": str(ctx.parent),
        "to_base": to_base,
        "base_rollout_genid": base_rollout_genid,
        "reason": "; ".join(reasons),
        "net_transitions": {"fail_to_pass": f2p, "pass_to_fail": p2f, "net_delta": net_delta},
        "unattributed_regressions": unattributed_list,
        "restored_files": restored_files,
    }
    _write_json(ctx.run_dir / "mutate" / "rollback.json", payload)
    return payload


def build_prompt(
    checkout: Path,
    observation: str,
    ctx: OperatorContext,
    *,
    rollback_info: dict[str, Any] | None = None,
) -> str:
    del observation
    template = dict(MANIFEST_TEMPLATE)
    template["iteration"] = ctx.genid
    if runner_name(ctx) == "harbor":
        repository = Path("/app/task/workspace")
        current_run = repository / "runs" / f"gen-{ctx.genid}"
        experiment = repository
    else:
        repository = checkout
        current_run = ctx.run_dir
        experiment = ctx.workspace
    analysis = current_run / "analyze" / "analysis"
    overview = analysis / "overview.md"
    attribution = analysis / "change_evaluation.json"
    details = analysis / "detail"
    cases = current_run / "analyze" / "evidence" / "cases.jsonl"
    rollout = current_run / "rollout"
    if ctx.parent in (None, "0"):
        prior_change = "No selected-parent mutate change exists for this baseline generation."
    else:
        parent_mutate = experiment / "runs" / f"gen-{ctx.parent}" / "mutate"
        prior_change = (
            f"Inspect the selected parent manifest and patch. Selected parent mutate artifacts: `{parent_mutate}`"
        )
    rollback_section = ""
    if isinstance(rollback_info, dict) and rollback_info.get("rolled_back") is True:
        rollback_section = (
            "# Automatic Rollback Applied\n\n"
            f"Generation `gen/{rollback_info.get('from_parent')}` regressed ({rollback_info.get('reason')}).\n"
            f"The framework has ALREADY deterministically restored `target/` to the best prior baseline "
            f"`gen/{rollback_info.get('to_base')}`.\n"
            "Do NOT manually revert the previous generation again. Inspect why `gen/"
            f"{rollback_info.get('from_parent')}` failed in `{attribution}` and its mutate patch, "
            "and execute a clean **PIVOT** (a new hypothesis or different component level) on top of "
            f"`gen/{rollback_info.get('to_base')}`.\n\n"
        )
    target_prompt = CODEX_AHE_PROMPT if (checkout / "target" / "codex.toml").is_file() else AHE_PROMPT
    return (
        f"{target_prompt.rstrip()}\n\n"
        f"{rollback_section}"
        "# Evidence reading order\n\n"
        f"1. Read `{overview}`.\n"
        f"2. Read `{attribution}` and decide KEEP, REVISE, or ROLLBACK + PIVOT.\n"
        f"3. Read only the relevant per-task reports under `{details}`.\n"
        f"4. {prior_change}\n"
        f"5. Use `{cases}` and raw rollout artifacts under `{rollout}` only to resolve missing or conflicting evidence.\n"
        "6. Edit the candidate and write the required AHE change manifest.\n\n"
        "# Evidence Locations\n\n"
        f"Repository: {repository}\n"
        f"Archive: {experiment / 'archive.jsonl'}\n"
        f"Current generation artifacts: {current_run}\n"
        f"Raw trace evidence: {current_run / 'analyze' / 'evidence'}\n\n"
        f"{render_artifact_guidance(ctx, experiment)}\n\n"
        f"{workspace_contract(checkout, ctx.config, action_paths=['target'])}\n\n"
        "# Required Final Output\n\nEdit the candidate directly. After checks and before the submission action, "
        f"write the following JSON object to `{MANIFEST_FILE}`. Write JSON only; this control file is removed "
        "before the candidate patch is created. Then submit normally.\n\n"
        f"```json\n{json.dumps(template, indent=2)}\n```\n"
    )


class AheMutate(MutateOperator):
    def mutate(self, checkout: Path, observation: str, ctx: OperatorContext) -> MutateResult:
        parent_ref = patch_parent_ref(checkout, ctx)
        out = ctx.run_dir / "mutate"
        out.mkdir(parents=True, exist_ok=True)
        rollback_info = _maybe_auto_rollback(checkout, ctx)
        prompt = build_prompt(checkout, observation, ctx, rollback_info=rollback_info)
        (out / "prompt.md").write_text(prompt)
        try:
            agent_run = run_agent(checkout, prompt, ctx)
        except AgentCommandError as exc:
            (out / "output.txt").write_text(exc.output)
            _write_json(out / "usage.json", _safe_usage(exc.usage))
            raise SystemExit(exc.returncode)

        manifest_error: ValueError | None = None
        manifest_source = "file"
        try:
            manifest = _read_manifest_file(checkout, ctx.genid)
        except ValueError as file_exc:
            try:
                manifest = _extract_manifest(agent_run.output, ctx.genid)
                manifest_source = "stdout"
            except ValueError:
                manifest = None
                manifest_error = file_exc

        patch = create_candidate_patch(
            checkout=checkout,
            parent_ref=parent_ref,
            surface=load_surface_policy(checkout),
            repair=False,
        )
        usage = _safe_usage(agent_run.usage)
        (out / "model_patch.diff").write_text(patch.diff)
        (out / "patch.diff").write_text(patch.diff)
        (out / "output.txt").write_text(agent_run.output)
        _write_json(out / "changed.json", patch.changed_paths)
        _write_json(out / "surface-check.json", patch.surface_report)
        _write_json(out / "usage.json", usage)

        manifest_policy = str(ctx.config.get("manifest_policy") or "strict")
        extra_manifest_notes: list[str] = []
        if manifest_error is not None:
            if manifest_policy != "best_effort":
                raise manifest_error
            (out / "manifest-error.txt").write_text(f"{manifest_error}\n", encoding="utf-8")
            manifest_note = "change-manifest: missing (best_effort)"
        else:
            assert manifest is not None
            _write_json(out / "change_manifest.json", manifest)
            manifest_note = "change-manifest: parsed"
            if manifest_source != "file":
                extra_manifest_notes.append(f"change-manifest-source: {manifest_source}")

        notes = [
            "operator: ahe",
            f"runner: {runner_name(ctx)}",
            manifest_note,
            *extra_manifest_notes,
            *(
                [f"auto-rollback: gen/{rollback_info['from_parent']} -> gen/{rollback_info['to_base']}"]
                if rollback_info is not None
                else []
            ),
            "written-by: operators/mutate.py",
            *patch.notes,
        ]
        (out / "rationale.md").write_text("\n".join(notes) + "\n")
        return MutateResult(changed=patch.changed_paths, notes=notes, usage=usage)


if __name__ == "__main__":
    sdk.main(AheMutate, config_schema=CONFIG)
