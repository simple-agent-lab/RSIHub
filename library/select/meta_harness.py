"""Use the strongest eligible Train variant as the editable checkout."""

from evolve.frozen import sdk
from evolve.frozen.interfaces import SelectOperator, SelectResult
from library._methods_shared.harness_search.trials import read
from library._methods_shared.meta_harness import history
from library.select._config import SELECT_CONFIG as CONFIG


class MetaHarnessSelect(SelectOperator):
    def pick(self, archive, ctx):
        seed = read(ctx.workspace / "runs/gen-1/analyze/seed.json", {})
        scores = {
            e["genid"]: e["avg_pass_rate"]
            for e in [seed, *history(ctx.workspace)]
            if e.get("avg_pass_rate") is not None
        }
        parent = max(archive.valid_parents(), key=lambda row: scores.get(str(row["genid"]), -1))
        return SelectResult(parents=[str(parent["genid"])])


if __name__ == "__main__":
    sdk.main(MetaHarnessSelect, config_schema=CONFIG)
