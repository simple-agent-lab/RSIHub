"""Re-test the integrated, frozen module library across the complete Train split."""

from evolve.frozen import sdk
from evolve.frozen.config import Config
from evolve.frozen.interfaces import ValidateOperator, ValidateResult
from library._methods_shared.harness_search.trials import execution_failed, paired_train, read

CONFIG = Config({})


class ModularRSIValidate(ValidateOperator):
    def validate(self, checkout, ctx):
        accepted = read(ctx.run_dir / "mutate/integrated.json", [])
        if not accepted:
            return ValidateResult(False, "No validated modules", [])
        _, scores, cases = paired_train(checkout, ctx)
        ok = bool(scores) and not execution_failed(cases)
        return ValidateResult(
            ok,
            "Integrated Train execution complete" if ok else "Integrated execution failed",
            ["validate/train.json", "validate/rollout/cases.json"],
        )


if __name__ == "__main__":
    sdk.main(ModularRSIValidate, config_schema=CONFIG)
