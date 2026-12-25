"""Only allow confirmed positive-gain branches that preserve matched Gate capabilities."""

from evolve.frozen import sdk
from evolve.frozen.config import Config, number
from evolve.frozen.interfaces import GateOperator, GateResult
from library._methods_shared.darwinx import compare
from library._methods_shared.harness_search.trials import paired_gate, read, save

CONFIG = Config(
    {
        "regression_budget": number(
            default=0.0, minimum=0, description="Gate regression mass tolerance in expected solves."
        )
    }
)


class DarwinXGate(GateOperator):
    def decide(self, child, parent, ctx):
        report = read(ctx.run_dir / "validate/promotion.json", {})
        pair = paired_gate(parent, child)
        if not pair:
            return GateResult("reject", "Incomplete or unmatched Gate evaluations")
        plan = read(ctx.run_dir / "select/darwinx.json")
        donor = None
        if plan["donor"]:
            matched = paired_gate(parent, sdk.row(ctx.workspace, plan["donor"]))
            if not matched:
                return GateResult("reject", "Missing matched donor evaluation")
            donor = matched[1]
        metric = compare(*pair, ctx.config["regression_budget"], donor)
        keep = metric["eligible"] and report.get("confirmed") is True
        save(ctx.run_dir / "gate/darwinx.json", {"metric": metric, "steering": keep})
        return GateResult(
            "accept" if keep else "reject",
            f"Train confirmed={report.get('confirmed', False)}, gain={metric['gain']:.3f}, "
            f"regression={metric['regression']:.3f}, lost union={len(metric['missing_union'])}",
        )


if __name__ == "__main__":
    sdk.main(DarwinXGate, config_schema=CONFIG)
