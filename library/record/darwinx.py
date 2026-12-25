"""Accumulate lineage gain and retain Train lessons from non-steering variants."""

from evolve.frozen import sdk
from evolve.frozen.config import Config
from evolve.frozen.interfaces import RecordOperator, RecordResult
from library._methods_shared.harness_search.trials import read, save

CONFIG = Config({})


class DarwinXRecord(RecordOperator):
    def annotate(self, child, ctx):
        root = ctx.run_dir
        report = read(root / "validate/promotion.json", {})
        rates = read(root / "validate/train.json", {}).get("child")
        if not rates or not report or child.get("status") != "complete":
            return RecordResult(fields={"note": "No measured DarwinX branch"})
        plan = read(root / "select/darwinx.json")
        screen = report["screen"]
        evidence = read(root / "analyze/evidence.json")
        lesson = {
            "genid": ctx.genid,
            "parent": ctx.parent,
            "donor": plan["donor"],
            "worked": screen["gained"],
            "regressed": screen["lost"],
            "kind": screen["kind"],
            "themes": evidence["themes"],
            "focus": evidence["focus"],
            "cluster": evidence["cluster"],
            "verdicts": [report[key] for key in ("promote", "probe_review") if key in report],
            "changed": read(root / "mutate/changed.json", []),
        }
        node = {
            "genid": ctx.genid,
            "parent": ctx.parent,
            "lesson": lesson,
            "rates": rates,
            "lineage_gain": plan["lineage_gain"] + screen["gain"],
            "confirmed": child.get("valid_parent") is True and report["confirmed"],
            "measured": child.get("selection_eligible") is True,
        }
        save(root / "record/node.json", node)
        return RecordResult(fields={"darwinx": node, "note": f"DarwinX {screen['kind']}, steering={node['confirmed']}"})


if __name__ == "__main__":
    sdk.main(DarwinXRecord, config_schema=CONFIG)
