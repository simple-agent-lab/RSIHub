"""Route failure, teacher and self-contrast evidence and recover the population memory."""

import subprocess

from evolve.frozen import sdk
from evolve.frozen.config import Config
from evolve.frozen.interfaces import AnalyzeOperator, AnalyzeResult
from library._methods_shared.darwinx import population, protected_baseline, signals, solved, theme
from library._methods_shared.harness_search.edit import review
from library._methods_shared.harness_search.trials import read, save, training_batch

CONFIG = Config({})


def capability_groups(checkout, ctx, routed, cases, memory):
    """Ground proposed capabilities in unresolved Train tasks and cover unassigned traces."""
    unresolved = {n: s for n, s in routed.items() if s["fail_indices"]}
    if not unresolved:
        return {}
    names = list(unresolved)
    response = review(
        checkout,
        ctx,
        ctx.run_dir / "analyze/judge/capabilities",
        "darwinx-capabilities",
        """Cluster the unresolved tasks by transferable capabilities the harness lacks.
For each task inspect the indexed trials and compare successful executions when available.
Use the prior branch lessons to distinguish repeated problems from already tried remedies.
Return {"groups":[{"capability":"short name","tasks":[0,1],"evidence":"specific divergence",
"hypothesis":"reusable mechanism"}]}. Use zero-based positions in names. Assign each task once.""",
        {"names": names, "signals": unresolved, "trials": cases, "memory": memory},
        min(ctx.timeout_s * 0.85, 1200),
    )
    groups = {}
    assigned = set()
    for item in response["groups"]:
        if not all(isinstance(item.get(k), str) and item[k].strip() for k in ("capability", "evidence", "hypothesis")):
            continue
        ids = item.get("tasks", [])
        if not isinstance(ids, list):
            continue
        key = item["capability"]
        if key in groups:
            continue
        tasks = []
        for i in ids:
            if type(i) is int and 0 <= i < len(names) and i not in assigned:
                assigned.add(i)
                tasks.append(names[i])
        if tasks:
            groups[key] = {"tasks": tasks, "evidence": item["evidence"], "hypothesis": item["hypothesis"]}
    for i, name in enumerate(names):
        if i not in assigned:
            failure = cases[unresolved[name]["fail_indices"][0]]
            groups.setdefault("unassigned-" + theme(failure), {"tasks": []})["tasks"].append(name)
    return groups


class DarwinXAnalyze(AnalyzeOperator):
    def analyze(self, checkout, ctx):
        root = ctx.run_dir / "analyze"
        cases, before, _ = training_batch(checkout, ctx)
        plan = read(ctx.run_dir / "select/darwinx.json")
        if plan["parent"] != ctx.parent:
            raise ValueError("Branch no longer matches selection plan")
        teachers = read(ctx.workspace / "artifacts/user/darwinx-teachers.json", {})
        routed, themes = signals(cases, before, teachers)
        if ctx.genid == "1":
            save(root / "seed.json", before)
        memory = [n["lesson"] for n in population(ctx.workspace)]
        preserve = solved(protected_baseline(before, plan)) | solved(plan["donor_rates"] or {})
        files = ["feedback.md", "evidence.json"]
        if plan["donor"]:
            donor = f"gen/{plan['donor']}"
            base = subprocess.check_output(
                ["git", "merge-base", f"gen/{ctx.parent}", donor], cwd=checkout, text=True
            ).strip()
            diff = subprocess.check_output(["git", "diff", "--binary", base, donor, "--", "target"], cwd=checkout)
            root.mkdir(exist_ok=True, parents=True)
            (root / "donor.diff").write_bytes(diff)
            files.append("donor.diff")
        groups = capability_groups(checkout, ctx, routed, cases, memory)
        focus = ctx.rng.choices(list(groups), weights=[len(v["tasks"]) for v in groups.values()])[0] if groups else None
        save(
            root / "evidence.json",
            {
                "plan": plan,
                "signals": routed,
                "themes": themes,
                "focus": focus,
                "cluster": groups.get(focus, {}),
                "capabilities": groups,
                "preserve": sorted(preserve),
                "extend": sorted(set(before) - preserve),
                "memory": memory,
            },
        )
        (root / "feedback.md").write_text(
            f"Branch {plan['strategy']} from {ctx.parent}. Focus on {focus}. See analyze/evidence.json.\n"
        )
        return AnalyzeResult(
            summary={"strategy": plan["strategy"], "themes": themes, "preserve": len(preserve)},
            artifacts=["analyze/" + p for p in files],
        )


if __name__ == "__main__":
    sdk.main(DarwinXAnalyze, config_schema=CONFIG)
