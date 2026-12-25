"""Implement an additive mutation or inherit the complementary effects of a donor."""

import subprocess

from evolve.frozen import sdk
from evolve.frozen.interfaces import MutateOperator
from library._methods_shared.harness_search.edit import propose
from library._methods_shared.harness_search.trials import read, save
from library.mutate._config import WORKSPACE_CONFIG as CONFIG


class DarwinXMutate(MutateOperator):
    def mutate(self, checkout, observation, ctx):
        plan = read(ctx.run_dir / "select/darwinx.json")
        inherited = ""
        if plan["donor"]:
            diff = (ctx.run_dir / "analyze/donor.diff").read_bytes()
            # git apply is atomic without --reject. Leave the primary tree intact on conflict.
            attempt = subprocess.run(
                ["git", "apply", "--whitespace=nowarn", "-"], cwd=checkout, input=diff, capture_output=True, check=False
            )
            save(ctx.run_dir / "mutate/inheritance.json", {"donor": plan["donor"], "applied": attempt.returncode == 0})
            inherited = (
                "The donor patch is already applied. Audit it and resolve behavioral conflicts."
                if attempt.returncode == 0
                else "The patch conflicted. Reconcile the donor manually in the primary tree."
            )
        action = (
            "Read analyze/donor.diff from the common ancestor. Integrate the useful changes of the second "
            "parent into this parent, adapting conflicts. The child must retain the union of their reliable solves."
            if plan["donor"]
            else "Choose one reusable capability missing from the focus cluster. Implement a small additive edit "
            "guarded to preserve behavior on the reliable solves and extend at least one failing or fragile task."
        )
        return propose(
            checkout,
            ctx,
            f"""Read runs/gen-{ctx.genid}/analyze/evidence.json and the corresponding
rollout/cases.json (indices are zero-based). {action} {inherited}
Inspect mixed outcomes by comparing successful and failed trajectories on the same task.
For walls use a provided successful reference if available, otherwise localize the failure.
Use the population memory, including regressions, and dominant cross-task themes.
Describe which behavior should improve and what could regress.""",
        )


if __name__ == "__main__":
    sdk.main(DarwinXMutate, config_schema=CONFIG)
