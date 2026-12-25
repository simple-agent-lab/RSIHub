"""Compare the frozen composition against its parent on matched Gate trials."""

from math import fsum

from evolve.frozen import sdk
from evolve.frozen.config import Config
from evolve.frozen.interfaces import GateOperator, GateResult
from library._methods_shared.harness_search.trials import paired_gate, save

CONFIG = Config({})


class ModularRSIGate(GateOperator):
    def decide(self, child, parent, ctx):
        pair = paired_gate(parent, child)
        if not pair:
            return GateResult("reject", "Incomplete paired Gate measurements")
        before, after = pair
        gain = fsum(after[k] - v for k, v in before.items())
        save(ctx.run_dir / "gate/composition.json", {"gain": gain, "tasks": len(before)})
        return GateResult("accept" if gain >= 0 else "reject", f"Integrated Gate gain {gain:.3f} expected solves")


if __name__ == "__main__":
    sdk.main(ModularRSIGate, config_schema=CONFIG)
