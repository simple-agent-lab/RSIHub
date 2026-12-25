"""Screen with paired avg@k, request reasoned verdicts and re-test inherited capabilities."""

from evolve.frozen import sdk
from evolve.frozen.config import Config, integer, number
from evolve.frozen.interfaces import ValidateOperator, ValidateResult
from library._methods_shared.darwinx import compare, protected_baseline
from library._methods_shared.harness_search.edit import review
from library._methods_shared.harness_search.trials import paired_train, read, replay, save

CONFIG = Config(
    {
        "regression_budget": number(
            default=0.0, minimum=0, description="Maximum sum of negative per-task changes on Train."
        ),
        "probe_attempts": integer(
            default=5, minimum=2, description="Independent repetitions on protected and improved tasks."
        ),
        "review_timeout_s": number(default=1200, minimum=1, description="Time limit per independent verdict."),
    }
)


def verdict(checkout, ctx, phase, before, after, cases, result, previous=None):
    evidence = read(ctx.run_dir / "analyze/evidence.json")
    names = {name for name in before if before[name] != after[name]}
    data = {
        "phase": phase,
        "metric": result,
        "before": before,
        "after": after,
        "patch": (ctx.run_dir / "mutate/patch.diff").read_text(),
        "prior_verdict": previous,
        "memory": evidence["memory"],
        "themes": evidence["themes"],
        "parent_trials": [r for r in read(ctx.run_dir / "rollout/cases.json") if r["task_name"] in names],
        "candidate_trials": [r for r in cases if r["task_name"] in names],
    }
    response = review(
        checkout,
        ctx,
        ctx.run_dir / "validate" / ("judge-" + phase),
        "darwinx-" + phase,
        f"""Act as an independent {phase} verifier. Inspect the measured trial deltas, relevant traces,
shared lessons and harness patch. Revert gains attributable to shortcuts, task-specific logic,
luck or regressions. For a probe check if the original gain survived re-testing. Return
{{"verdict":"promote" or "revert","reason":"specific evidence and reusable lesson"}}.""",
        data,
        ctx.config["review_timeout_s"],
    )
    if response.get("verdict") not in {"promote", "revert"} or not str(response.get("reason") or "").strip():
        raise ValueError("Missing a reasoned DarwinX verdict")
    return response


class DarwinXValidate(ValidateOperator):
    def validate(self, checkout, ctx):
        root = ctx.run_dir / "validate"
        plan = read(ctx.run_dir / "select/darwinx.json")
        budget = ctx.config["regression_budget"]
        before, after, cases = paired_train(checkout, ctx)
        if not after:
            return ValidateResult(False, "Incomplete Train batch", ["validate/train.json"])
        before = protected_baseline(before, plan)
        donor = plan["donor_rates"]
        screen = compare(before, after, budget, donor)
        report = {"baseline": before, "screen": screen, "confirmed": False}
        if screen["eligible"]:
            initial = verdict(checkout, ctx, "promote", before, after, cases, screen)
            report["promote"] = initial
            if initial["verdict"] == "promote":
                probe_k = ctx.config["probe_attempts"]
                if probe_k <= read(root / "train.json")["attempts"]:
                    raise ValueError("Preservation probe must use more repetitions than screening")
                names = {n for n in before if before[n] > 0 or after[n] > 0 or (donor or {}).get(n, 0) > 0}
                trials, probe = replay(checkout, ctx, root / "probe", names, probe_k)
                report["probe_rates"] = probe
                if not probe:
                    save(root / "promotion.json", report)
                    return ValidateResult(False, "Incomplete preservation probe", ["validate/promotion.json"])
                baseline = {n: before[n] for n in names}
                inherited = {n: donor[n] for n in names} if donor else None
                probe_metric = compare(baseline, probe, budget, inherited)
                report["probe"] = probe_metric
                if probe_metric["eligible"]:
                    final = verdict(checkout, ctx, "probe", baseline, probe, trials, probe_metric, initial)
                    report["probe_review"] = final
                    report["confirmed"] = final["verdict"] == "promote"
        save(root / "promotion.json", report)
        # Scored losers must still get a tag and evaluation so they can donate a patch.
        return ValidateResult(
            True,
            "Measured for archive. Steering requires both promotion and Gate.",
            ["validate/train.json", "validate/promotion.json"],
        )


if __name__ == "__main__":
    sdk.main(DarwinXValidate, config_schema=CONFIG)
