"""GEPA strategy: reflect on one component's trajectories, skip perfect batches, or apply Pareto merge."""

# ruff: noqa: E402

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from evolve.agent import AgentCommandError
from evolve.frozen import sdk
from evolve.frozen.config import boolean, custom, integer, string
from evolve.frozen.interfaces import MutateOperator, MutateResult, OperatorContext
from evolve.patching import create_candidate_patch, load_surface_policy, patch_parent_ref
from library._methods_shared.gepa import (
    apply_component_merge,
    component_paths,
    component_specs,
    load_merge_plan,
    normalize_components,
    normalize_required_placeholders,
    read_json,
    required_placeholders_for_components,
    selected_component_names,
    verify_component_scope,
)
from library._shared.artifacts import render_artifact_guidance
from library._shared.runners import run_agent, runner_name
from library.mutate._config import WORKSPACE_CONFIG
from library.mutate._support.workspace import workspace_contract

CONFIG = WORKSPACE_CONFIG.extend(
    {
        "components": custom(
            normalize_components,
            exported_type="object",
            required=True,
            description="Named candidate components and their relative paths (or YAML path#dotted.key).",
        ),
        "component_strategy": string(
            default="round_robin",
            choices=("round_robin", "all"),
        ),
        "enforce_component_scope": boolean(
            description="Strictly enforce that reflective mutation edits only the selected component path(s)/YAML key(s).",
        ),
        "skip_perfect_score": boolean(
            description="Skip LLM mutation and return no changes when rollout marks skip_mutation=true.",
        ),
        "max_examples": integer(default=10, minimum=1),
        "required_placeholders": custom(
            normalize_required_placeholders,
            exported_type="object",
            default=[],
            description="Literal placeholders required either globally (list) or per component (mapping).",
        ),
    }
)


GEPA_PROMPT = """# GEPA Reflective Mutation

Improve the live candidate using reflective feedback from its executions.
Read the proposal inputs from the files listed below, inspect the candidate,
and edit the checkout directly. Preserve behavior that worked. Do not encode
benchmark answers or change the evaluator, dataset, splits, Harbor adapter,
mechanism, credentials, endpoint, model, or resource limits.

Treat `Feedback.natural_language_feedback` in each reflective example as the
primary evaluator signal. Absorb its concrete prose critique into the mutation
hypothesis. The execution reward is only a protocol completion signal; it is not
a quality score and must not replace the natural-language feedback.

When a component path is a skill directory, treat the whole directory as one
component: `SKILL.md` is its required entrypoint, while `references/`,
`scripts/`, `assets/`, and `agents/openai.yaml` are bundled behavior resources.
Inspect existing resources and add, update, or remove them coherently with the
entrypoint. Run any changed scripts before finishing.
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


def _agent_path(path: Path, ctx: OperatorContext) -> str:
    if runner_name(ctx) == "harbor":
        for root in (ctx.checkout, ctx.workspace):
            try:
                relative = path.relative_to(root).as_posix()
            except ValueError:
                continue
            return f"/app/task/workspace/{relative}"
        raise ValueError(f"GEPA agent input path is outside the candidate and workspace: {path}")
    return str(path.resolve())


def build_prompt(checkout: Path, ctx: OperatorContext) -> tuple[str, dict[str, Any]]:
    components = component_paths(ctx.config)
    specs_by_name = component_specs(components)
    selected = selected_component_names(ctx.config, ctx.genid)
    focus_specs = [spec for name in selected for spec in specs_by_name[name]]
    focus_paths = [spec.raw for spec in focus_specs]
    enforce_scope = ctx.config.get("enforce_component_scope") is True

    evidence_root = ctx.run_dir / "analyze" / "evidence"
    manifest_path = evidence_root / "manifest.json"
    manifest = read_json(manifest_path)
    if not isinstance(manifest, dict) or not isinstance(manifest.get("component_evidence"), dict):
        raise ValueError(f"missing GEPA component evidence manifest: {manifest_path}")
    component_evidence = manifest["component_evidence"]
    evidence_files: dict[str, str] = {}
    example_counts: dict[str, int] = {}
    for name in selected:
        entry = component_evidence.get(name)
        if not isinstance(entry, dict) or not isinstance(entry.get("file"), str):
            raise ValueError(f"missing GEPA evidence for component {name!r}: {manifest_path}")
        evidence_path = evidence_root / entry["file"]
        if not evidence_path.is_file():
            raise ValueError(f"missing GEPA component evidence: {evidence_path}")
        evidence_files[name] = _agent_path(evidence_path, ctx)
        example_counts[name] = int(entry.get("records") or 0)

    required_placeholders = required_placeholders_for_components(
        ctx.config.get("required_placeholders"),
        selected,
        focus_specs,
    )
    placeholder_rule = (
        "Preserve these literal template expressions: "
        + ", ".join(f"`{value}`" for value in required_placeholders)
        + "."
        if required_placeholders
        else ""
    )
    yaml_specs = [spec for spec in focus_specs if spec.is_yaml_field]
    yaml_rule = (
        "YAML field-scope constraint: edit ONLY the following YAML key path(s) and leave every other "
        "YAML key, numeric setting, and file untouched (file must remain valid YAML): "
        + ", ".join(f"`{spec.path}` -> `{spec.yaml_key_dotted}`" for spec in yaml_specs)
        + "."
        if enforce_scope and yaml_specs
        else ""
    )
    experiment = Path("/app/task/workspace") if runner_name(ctx) == "harbor" else ctx.workspace
    component_inputs = "\n".join(
        f"- `{name}` evidence: `{evidence_files[name]}`\n"
        f"  Candidate focus paths: {', '.join(f'`{path}`' for path in components[name])}"
        for name in selected
    )
    contract = workspace_contract(
        checkout,
        ctx.config,
        action_paths=focus_paths if enforce_scope else None,
    )
    scope_action = (
        "3. ONLY modify the selected component path(s)/YAML key(s) listed above; edits outside that scope are rejected."
        if enforce_scope
        else "3. You may modify any file allowed by the candidate workspace contract."
    )
    extra_rules = "\n\n".join(part for part in (placeholder_rule, yaml_rule) if part)
    prompt = (
        f"{GEPA_PROMPT.rstrip()}\n\n"
        f"{contract}\n\n"
        "## Inputs\n\n"
        "Read these files before deciding what to change:\n\n"
        f"1. Evidence manifest: `{_agent_path(manifest_path, ctx)}`\n"
        f"2. Selected component evidence:\n{component_inputs}\n"
        f"3. Inspect the live candidate under `{_agent_path(checkout / 'target', ctx)}`. "
        "Start with the candidate focus paths above, then inspect related target files when useful.\n\n"
        f"{extra_rules}\n\n"
        f"{render_artifact_guidance(ctx, experiment)}\n\n"
        "## Required action\n\n"
        "1. Compare high- and low-reward trajectories and verifier feedback.\n"
        "2. Infer a transferable lesson and make one coherent improvement to the live candidate.\n"
        f"{scope_action}\n"
        "4. Run proportionate checks, verify the diff, and summarize the hypothesis and expected effect.\n"
    )
    proposal = {
        "mode": "reflective",
        "parent": ctx.parent,
        "components": selected,
        "paths": focus_paths,
        "enforce_component_scope": enforce_scope,
        "evidence_manifest": manifest_path.relative_to(ctx.workspace).as_posix(),
        "evidence_files": {
            name: (evidence_root / component_evidence[name]["file"]).relative_to(ctx.workspace).as_posix()
            for name in selected
        },
        "example_counts": example_counts,
    }
    return prompt, proposal


class GepaMutate(MutateOperator):
    def _mutate_merge(self, checkout: Path, ctx: OperatorContext, merge_plan: dict[str, Any]) -> MutateResult:
        parent_ref = patch_parent_ref(checkout, ctx)
        out = ctx.run_dir / "mutate"
        out.mkdir(parents=True, exist_ok=True)
        components = component_paths(ctx.config)
        specs_by_name = component_specs(components)
        ancestor = str(merge_plan["ancestor"])
        parent_a = str(merge_plan["parent_a"])
        parent_b = str(merge_plan["parent_b"])
        component_sources = {str(k): str(v) for k, v in (merge_plan.get("component_sources") or {}).items()}

        touched_files = apply_component_merge(
            repo_root=ctx.workspace,
            checkout=checkout,
            components=components,
            ancestor=ancestor,
            component_sources=component_sources,
        )
        patch = create_candidate_patch(
            checkout=checkout,
            parent_ref=parent_ref,
            surface=load_surface_policy(checkout),
            repair=False,
        )
        violations = list(patch.surface_report.get("violations") or [])
        usage = {"usd": 0}
        changed_components = sorted(name for name, src in component_sources.items() if src != parent_a)
        proposal = {
            "mode": "merge",
            "parent": ctx.parent,
            "parent_a": parent_a,
            "parent_b": parent_b,
            "ancestor": ancestor,
            "component_sources": component_sources,
            "components": changed_components or list(components),
            "paths": touched_files,
        }
        _write_json(out / "proposal.json", proposal)
        (out / "model_patch.diff").write_text(patch.diff)
        (out / "patch.diff").write_text(patch.diff)
        (out / "output.txt").write_text(
            f"Deterministic GEPA Pareto merge of gen/{parent_a} and gen/{parent_b} (ancestor gen/{ancestor}).\n"
        )
        _write_json(out / "changed.json", patch.changed_paths)
        _write_json(out / "surface-check.json", patch.surface_report)
        _write_json(out / "usage.json", usage)
        if violations:
            raise SystemExit("GEPA merge operator changed paths outside the mutable surface: " + ", ".join(violations))

        # Verify per-component required placeholders survived the merge
        placeholder_violations: list[str] = []
        for comp_name, comp_specs in specs_by_name.items():
            placeholders = required_placeholders_for_components(
                ctx.config.get("required_placeholders"),
                [comp_name],
                comp_specs,
            )
            if not placeholders:
                continue
            check = verify_component_scope(
                checkout=checkout,
                parent_ref=parent_ref,
                changed_paths=[spec.path for spec in comp_specs if spec.path in touched_files],
                selected_specs=comp_specs,
                required_placeholders=placeholders,
            )
            if check.details.get("missing_placeholders"):
                placeholder_violations.append(
                    f"{comp_name}: missing {', '.join(check.details['missing_placeholders'])}"
                )
        if placeholder_violations:
            raise SystemExit("GEPA merge output missing required placeholders: " + "; ".join(placeholder_violations))

        notes = [
            "operator: gepa",
            "mode: merge",
            f"merge_parents: {parent_a}, {parent_b}",
            f"merge_ancestor: {ancestor}",
            "components: " + ", ".join(proposal["components"]),
            "written-by: operators/mutate.py",
            *patch.notes,
        ]
        (out / "rationale.md").write_text("\n".join(notes) + "\n")
        return MutateResult(changed=patch.changed_paths, notes=notes, usage=usage)

    def _mutate_skip_perfect(self, ctx: OperatorContext) -> MutateResult:
        out = ctx.run_dir / "mutate"
        out.mkdir(parents=True, exist_ok=True)
        usage = {"usd": 0}
        proposal = {
            "mode": "skip_perfect",
            "parent": ctx.parent,
            "skip_reason": "all_perfect_minibatch",
            "components": [],
            "paths": [],
        }
        _write_json(out / "proposal.json", proposal)
        _write_json(out / "changed.json", [])
        _write_json(out / "usage.json", usage)
        (out / "output.txt").write_text(
            "Skipped reflective mutation: all sampled minibatches achieved perfect score.\n"
        )
        notes = [
            "operator: gepa",
            "mode: skip_perfect",
            "skipped: all_perfect_minibatch",
            "written-by: operators/mutate.py",
        ]
        (out / "rationale.md").write_text("\n".join(notes) + "\n")
        return MutateResult(changed=[], notes=notes, usage=usage)

    def mutate(self, checkout: Path, observation: str, ctx: OperatorContext) -> MutateResult:
        del observation
        merge_plan = load_merge_plan(ctx.run_dir, ctx.workspace, ctx.genid)
        if merge_plan is not None and merge_plan.get("mode") == "merge":
            return self._mutate_merge(checkout, ctx, merge_plan)

        if ctx.config.get("skip_perfect_score") is True:
            rollout_summary = read_json(ctx.run_dir / "rollout" / "summary.json")
            if isinstance(rollout_summary, dict) and rollout_summary.get("skip_mutation") is True:
                return self._mutate_skip_perfect(ctx)

        parent_ref = patch_parent_ref(checkout, ctx)
        out = ctx.run_dir / "mutate"
        out.mkdir(parents=True, exist_ok=True)
        prompt, proposal = build_prompt(checkout, ctx)
        (out / "prompt.md").write_text(prompt)
        _write_json(out / "proposal.json", proposal)
        try:
            agent_run = run_agent(checkout, prompt, ctx)
        except AgentCommandError as exc:
            (out / "output.txt").write_text(exc.output)
            _write_json(out / "usage.json", _safe_usage(exc.usage))
            raise SystemExit(exc.returncode)

        patch = create_candidate_patch(
            checkout=checkout,
            parent_ref=parent_ref,
            surface=load_surface_policy(checkout),
            repair=False,
        )
        violations = list(patch.surface_report.get("violations") or [])
        usage = _safe_usage(agent_run.usage)
        (out / "model_patch.diff").write_text(patch.diff)
        (out / "patch.diff").write_text(patch.diff)
        (out / "output.txt").write_text(agent_run.output)
        _write_json(out / "changed.json", patch.changed_paths)
        _write_json(out / "surface-check.json", patch.surface_report)
        _write_json(out / "usage.json", usage)
        if violations:
            raise SystemExit("GEPA mutate operator changed paths outside the mutable surface: " + ", ".join(violations))

        if ctx.config.get("enforce_component_scope") is True and patch.changed_paths:
            specs_by_name = component_specs(component_paths(ctx.config))
            selected = list(proposal["components"])
            focus_specs = [spec for name in selected for spec in specs_by_name[name]]
            placeholders = required_placeholders_for_components(
                ctx.config.get("required_placeholders"),
                selected,
                focus_specs,
            )
            scope_check = verify_component_scope(
                checkout=checkout,
                parent_ref=parent_ref,
                changed_paths=patch.changed_paths,
                selected_specs=focus_specs,
                required_placeholders=placeholders,
            )
            _write_json(
                out / "scope-check.json",
                {"ok": scope_check.ok, "violations": scope_check.violations, **scope_check.details},
            )
            if not scope_check.ok:
                raise SystemExit(
                    "GEPA mutate operator violated single-component scope: " + "; ".join(scope_check.violations)
                )

        notes = [
            "operator: gepa",
            f"runner: {runner_name(ctx)}",
            "components: " + ", ".join(proposal["components"]),
            "written-by: operators/mutate.py",
            *patch.notes,
        ]
        (out / "rationale.md").write_text("\n".join(notes) + "\n")
        return MutateResult(changed=patch.changed_paths, notes=notes, usage=usage)


if __name__ == "__main__":
    sdk.main(GepaMutate, config_schema=CONFIG)
