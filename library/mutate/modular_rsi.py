"""Evolve independent modules, screen their diffs and run a cross-module integration pass."""

import json
import subprocess
import tempfile
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path

from evolve.frozen import sdk
from evolve.frozen.config import integer, number
from evolve.frozen.interfaces import MutateOperator
from evolve.git import add_worktree, remove_worktree
from library._methods_shared.harness_search.edit import finish, patch_for, review
from library._methods_shared.harness_search.trials import execution_failed, read, replay, save, training_batch
from library._methods_shared.modular_rsi import MODULES
from library._methods_shared.modular_rsi.scope import compose, extract, ownership, refine
from library._shared.runners import harbor
from library.mutate._config import WORKSPACE_CONFIG

CONFIG = WORKSPACE_CONFIG.extend(
    {
        "review_timeout_s": number(
            default=900, minimum=1, description="Time limit per review or integration decision."
        ),
        "smoke_tasks": integer(default=2, minimum=1, description="Train tasks per module execution check."),
        "max_modules": integer(
            default=5, minimum=1, maximum=5, description="Maximum independent module edits per generation."
        ),
    }
)


@contextmanager
def isolated(checkout, ctx):
    with tempfile.TemporaryDirectory(prefix="module-") as tmp:
        branch = Path(tmp) / "checkout"
        add_worktree(checkout, branch, f"gen/{ctx.parent}")
        try:
            yield branch
        finally:
            remove_worktree(checkout, branch)


def screen(checkout, ctx, root, changes, tasks, usages):
    """Reconstruct edits, review the actual diff, and check execution on sampled Train tasks."""
    with isolated(checkout, ctx) as branch:
        compose(branch, changes)
        patch = patch_for(branch, ctx)
        if not patch.changed_paths or not patch.surface_report["ok"]:
            raise ValueError("Out-of-scope or empty composed patch")
        root.mkdir(parents=True, exist_ok=True)
        (root / "module.diff").write_text(patch.diff)
        decision = review(
            checkout,
            ctx,
            root / "review",
            "modular-review",
            """Review this diff for modular ownership, generality, compatibility and likely activation.
Reject instance-specific answers, new dependencies, irrelevant actions and changes that bypass the task.
Return {"accept":true or false,"reason":"concrete evidence from the diff"}.""",
            {"diff": patch.diff, "modules": {u["module"]: MODULES[u["module"]] for u in changes}},
            ctx.config["review_timeout_s"],
        )
        usages.append(read(root / "review/usage.json"))
        if decision.get("accept") is not True or not decision.get("reason"):
            raise ValueError(f"Diff rejected: {decision.get('reason')}")
        trials, scores = replay(branch, ctx, root / "execution", tasks, 1)
        if not scores or execution_failed(trials):
            raise ValueError("Execution check failed")
        return patch.diff, trials


def edit_module(checkout, ctx, root, module, proposals, usages):
    scope = ownership(checkout)[module]
    history = [
        row[module]
        for p in sorted((ctx.workspace / "runs").glob("gen-*/record/modules.json"))
        if module in (row := read(p))
    ]
    evidence = {"module": module, "scope": scope, "proposals": proposals, "history": history}
    save(root / "input.json", evidence)
    with isolated(checkout, ctx) as branch:
        config = {**ctx.config, "jobs_dir": str(root / "editor-jobs")}
        agent_ctx = replace(ctx, checkout=branch, run_dir=root, config=config, genid=f"{ctx.genid}-{module}")
        result = harbor.run_agent(
            branch,
            f"""Implement one coherent improvement to {module} only.
Responsibility: {MODULES[module]} Read training-evidence.json for the ranked findings and history.
Preserve earlier capabilities. Consolidate similar routines. Use one or both editable interfaces:
1. Edit {scope["policy_file"]} to define a reusable, task-conditional function library in this exact format:
{{"functions":[{{"name":"short_name","when":"activation condition","behavior":"specific reusable procedure"}}]}}.
The framework renders these functions into the acting agent's instructions for task-aware selection.
2. If available, edit only these existing DefaultAgent method bodies in agents/default.py: {scope["allowed_methods"]}.
No other edits. Leave the parent unchanged if evidence is insufficient.""",
            agent_ctx,
            evidence_packet=json.dumps(evidence, ensure_ascii=False),
        )
        usages.append(result.usage)
        # Porcelain collapses a new directory to one entry. Check every file.
        paths = []
        for args in (["diff", "--name-only", "-z", "HEAD"], ["ls-files", "-z", "--others", "--exclude-standard"]):
            paths.extend(filter(None, subprocess.check_output(["git", *args], cwd=branch, text=True).split("\0")))
        return extract(checkout, branch, module, paths)


class ModularRSIMutate(MutateOperator):
    def mutate(self, checkout, observation, ctx):
        if ctx.config["runner"] != "harbor" or ctx.config.get("expose_gate_data"):
            raise ValueError("ModularRSI requires isolated Harbor editing without Gate data")
        root = ctx.run_dir / "mutate"
        proposals = read(ctx.run_dir / "analyze/proposals.json")
        _, before, _ = training_batch(checkout, ctx)
        tasks = ctx.rng.sample(sorted(before), min(len(before), ctx.config["smoke_tasks"]))
        ordered = sorted(proposals, key=lambda m: -proposals[m][0]["votes"])[: ctx.config["max_modules"]]
        accepted = []
        outcomes = {}
        usages = []
        for module in ordered:
            folder = root / module
            try:
                update = edit_module(checkout, ctx, folder, module, proposals[module], usages)
                diff, _ = screen(checkout, ctx, folder, [update], tasks, usages)
            except (ValueError, SyntaxError) as exc:
                outcomes[module] = {"accepted": False, "reason": str(exc)}
                continue
            accepted.append(update)
            outcomes[module] = {"accepted": True, "change": update}
        save(root / "modules.json", outcomes)
        if len(accepted) > 1:
            diff, trials = screen(checkout, ctx, root / "combined", accepted, tasks, usages)
            decision = review(
                checkout,
                ctx,
                root / "run-in",
                "modular-integrate",
                """Inspect the combined diff and integrated execution traces. Look for duplicated routines,
interaction conflicts and unnecessary steps. Preserve compatible modules. Retire conflicting updates or
merge redundant policies under existing function names. No new capabilities. Return
{"reason":"evidence","retire":["module to drop"],"refine":{"module":{"functions":[...]}}}.
An empty retire list and empty refine object retain all updates.""",
                {"changes": accepted, "diff": diff, "trials": trials},
                ctx.config["review_timeout_s"],
            )
            usages.append(read(root / "run-in/usage.json"))
            revised = refine(accepted, decision)
            if revised and revised != accepted:
                diff, _ = screen(checkout, ctx, root / "refined", revised, tasks, usages)
            accepted = revised
        save(root / "integrated.json", accepted)
        if accepted:
            subprocess.run(
                ["git", "apply", "--whitespace=nowarn", "-"], cwd=checkout, text=True, input=diff, check=True
            )
        return finish(checkout, ctx, [f"Integrated {len(accepted)} of {len(ordered)} proposed modules"], usages)


if __name__ == "__main__":
    sdk.main(ModularRSIMutate, config_schema=CONFIG)
