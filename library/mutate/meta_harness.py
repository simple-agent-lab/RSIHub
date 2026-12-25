"""Let one coding proposer retrieve prior code and trajectories and build one new harness."""

from evolve.frozen import sdk
from evolve.frozen.interfaces import MutateOperator
from library._methods_shared.harness_search.edit import propose
from library.mutate._config import WORKSPACE_CONFIG as CONFIG


class MetaHarnessMutate(MutateOperator):
    def mutate(self, checkout, observation, ctx):
        return propose(
            checkout,
            ctx,
            f"""Run iteration {ctx.genid} of Meta-Harness. Produce one new variant.
Start with runs/gen-{ctx.genid}/analyze/history.json and frontier.json.
Retrieve files with shell tools as needed. The index points to every measured variant's source and
per-trial traces. Compare successes, failures, and previous ideas, including lower-scoring variants.
Choose your own hypothesis and starting implementation. You can combine ideas or replace the
architecture. Copy any code you need into target/ so the result runs independently.
Optimize mean Train pass rate. The outer loop runs the trials. Explain your change and prediction
in your final message.""",
        )


if __name__ == "__main__":
    sdk.main(MetaHarnessMutate, config_schema=CONFIG)
