"""Measure each proposal on the full search batch regardless of its rank."""

from evolve.frozen import sdk
from evolve.frozen.config import Config
from evolve.frozen.interfaces import ValidateOperator, ValidateResult
from library._methods_shared.harness_search.trials import paired_train

CONFIG = Config({})


class MetaHarnessValidate(ValidateOperator):
    def validate(self, checkout, ctx):
        _, after, _ = paired_train(checkout, ctx)
        return ValidateResult(
            accept=bool(after),
            reason="Train measured" if after else "Incomplete Train evaluation",
            artifacts=["validate/train.json", "validate/rollout/cases.json"],
        )


if __name__ == "__main__":
    sdk.main(MetaHarnessValidate, config_schema=CONFIG)
