"""Keep each measured harness accessible, even when it loses on average."""

from evolve.frozen import sdk
from evolve.frozen.config import Config
from evolve.frozen.interfaces import RecordOperator, RecordResult
from library._methods_shared.harness_search.trials import read, save
from library._methods_shared.meta_harness import publish
from library._shared.artifacts import artifact_generation_relative

CONFIG = Config({})


class MetaHarnessRecord(RecordOperator):
    def annotate(self, child, ctx):
        scores = read(ctx.run_dir / "validate/train.json", {}).get("child")
        if not scores or child.get("status") != "complete":
            return RecordResult(fields={"note": "No complete variant to publish"})
        variant = publish(
            ctx.workspace,
            ctx.workspace,
            artifact_generation_relative(ctx.genid) / "meta-harness",
            ctx.genid,
            ctx.parent,
            scores,
            read(ctx.run_dir / "validate/rollout/cases.json"),
        )
        save(ctx.run_dir / "record/variant.json", variant)
        return RecordResult(fields={"note": f"Train average {variant['avg_pass_rate']:.4f}", "meta_harness": variant})


if __name__ == "__main__":
    sdk.main(MetaHarnessRecord, config_schema=CONFIG)
