"""Branch from confirmed lineages and periodically recombine complementary specialists."""

from evolve.frozen import sdk
from evolve.frozen.config import integer, number
from evolve.frozen.interfaces import SelectOperator, SelectResult
from library._methods_shared.darwinx import choose, population
from library._methods_shared.harness_search.trials import read, save
from library.select._config import SELECT_CONFIG

CONFIG = SELECT_CONFIG.extend(
    {
        "broaden_probability": number(
            default=0.5, minimum=0, maximum=1, description="Probability of favoring less expanded lineages."
        ),
        "merge_every": integer(
            default=3, minimum=1, description="Attempt a two-parent recombination every N generations."
        ),
    }
)


class DarwinXSelect(SelectOperator):
    def pick(self, archive, ctx):
        nodes = population(ctx.workspace)
        seed = read(ctx.workspace / "runs/gen-1/analyze/seed.json", {})
        nodes.insert(
            0,
            {
                "genid": "0",
                "parent": None,
                "rates": seed or {"genesis": 0.0},
                "confirmed": True,
                "measured": bool(seed),
                "lineage_gain": 0.0,
            },
        )
        valid = {str(r["genid"]) for r in archive.valid_parents()}
        plan = choose(
            nodes, valid, ctx.rng, ctx.config["broaden_probability"], int(ctx.genid) % ctx.config["merge_every"] == 0
        )
        save(ctx.run_dir / "darwinx.json", plan)
        return SelectResult(parents=[plan["parent"]])


if __name__ == "__main__":
    sdk.main(DarwinXSelect, config_schema=CONFIG)
