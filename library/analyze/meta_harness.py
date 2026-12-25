"""Publish the full experiment index and per-task frontier for filesystem retrieval."""

from evolve.frozen import sdk
from evolve.frozen.config import Config
from evolve.frozen.interfaces import AnalyzeOperator, AnalyzeResult
from library._methods_shared.harness_search.trials import read, save, training_batch
from library._methods_shared.meta_harness import frontier, history, publish

CONFIG = Config({})


class MetaHarnessAnalyze(AnalyzeOperator):
    def analyze(self, checkout, ctx):
        root = ctx.run_dir / "analyze"
        cases, before, _ = training_batch(checkout, ctx)
        seed_file = ctx.workspace / "runs/gen-1/analyze/seed.json"
        seed = read(seed_file)
        if seed is None:
            if ctx.parent != "0":
                raise ValueError("Missing genesis measurements")
            seed = publish(
                ctx.workspace, checkout, seed_file.parent.relative_to(ctx.workspace) / "seed", "0", None, before, cases
            )
            save(seed_file, seed)
        entries = [seed, *history(ctx.workspace)]
        leaders = frontier(entries)
        save(root / "history.json", entries)
        save(root / "frontier.json", leaders)
        save(
            root / "parent-rerun.json",
            {"genid": ctx.parent, "per_task": before, "traces": f"runs/gen-{ctx.genid}/rollout/cases.json"},
        )
        (root / "feedback.md").write_text(
            f"Search history and frontier are in runs/gen-{ctx.genid}/analyze/. "
            f"Current checkout is candidate {ctx.parent}. The latest rollout belongs to that parent.\n"
        )
        return AnalyzeResult(
            summary={"candidates": len(entries), "best": leaders["_best"]},
            artifacts=["analyze/" + p for p in ("feedback.md", "history.json", "frontier.json", "parent-rerun.json")],
        )


if __name__ == "__main__":
    sdk.main(MetaHarnessAnalyze, config_schema=CONFIG)
