"""Collect same-task contrasts, recover historical wins and vote on function-level changes."""

from collections import Counter

from evolve.frozen import sdk
from evolve.frozen.config import Config, integer, number
from evolve.frozen.interfaces import AnalyzeOperator, AnalyzeResult
from library._methods_shared.harness_search.edit import review
from library._methods_shared.harness_search.trials import save, training_batch
from library._methods_shared.modular_rsi import MODULES, group_cases, rank, supported, trajectory_memory
from library._methods_shared.modular_rsi.scope import ownership

CONFIG = Config(
    {
        "analysis_timeout_s": number(
            default=1200, minimum=1, description="Time limit per analysis or clustering call."
        ),
        "batch_size": integer(default=10, minimum=1, description="Number of distinct Train tasks per evidence packet."),
    }
)


class ModularRSIAnalyze(AnalyzeOperator):
    def analyze(self, checkout, ctx):
        root = ctx.run_dir / "analyze"
        cases, before, k = training_batch(checkout, ctx)
        if k < 2:
            raise ValueError("Repeat the same parent at least twice per task")
        groups = group_cases(cases, trajectory_memory(ctx))
        modes = {name: group["mode"] for name, group in groups.items()}
        save(root / "groups.json", modes)
        findings = []
        dropped = 0
        size = ctx.config["batch_size"]
        timeout = ctx.config["analysis_timeout_s"]
        for i in range(0, len(groups), size):
            batch = {n: groups[n] for n in list(groups)[i : i + size]}
            data = review(
                checkout,
                ctx,
                root / "judge" / f"batch-{i}",
                f"modular-analyze-{i}",
                """Diagnose each task separately. Compare a passing and failing trial on mixed tasks.
Use a previous success when available for an all-failure task. Otherwise diagnose visible deficiencies.
Look for wasted work on all-success tasks. Attribute actionable findings to the responsible module
and function. Cite trial keys within that task, including BOTH outcomes when available.
Return {"findings":[{"task":"exact task key","module":"module key","function":"function or policy name",
"trials":["0","1"],"evidence":"concrete divergence at specific steps","mechanism":"why",
"change":"transferable improvement"}]}. Omit unsupported hypotheses.""",
                {"tasks": batch, "modules": MODULES, "scope": ownership(checkout)},
                timeout,
            )
            for f in data["findings"]:
                if supported(f, batch):
                    findings.append(f)
                else:
                    dropped += 1
        clusters = []
        if findings:
            clusters = review(
                checkout,
                ctx,
                root / "judge/cluster",
                "modular-cluster",
                """Group findings by equivalent mechanism and proposed change within the same module and
exact function. Return {"clusters":[[0,2],[1]]} using zero-based finding indices.
Include each index exactly once. Keep distinct mechanisms in separate groups.""",
                {"findings": findings},
                timeout,
            )["clusters"]
        proposals = rank(findings, clusters)
        save(root / "proposals.json", proposals)
        (root / "feedback.md").write_text(
            f"{len(findings)} grounded findings for {len(proposals)} modules on {len(before)} tasks.\n"
        )
        return AnalyzeResult(
            summary={
                "groups": dict(Counter(modes.values())),
                "findings": len(findings),
                "invalid_citations": dropped,
                "modules": list(proposals),
            },
            artifacts=["analyze/feedback.md", "analyze/groups.json", "analyze/proposals.json"],
        )


if __name__ == "__main__":
    sdk.main(ModularRSIAnalyze, config_schema=CONFIG)
