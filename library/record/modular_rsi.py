"""Retain per-module revisions, rejected proposals and integration dispositions."""

from evolve.frozen import sdk
from evolve.frozen.config import Config
from evolve.frozen.interfaces import RecordOperator, RecordResult
from library._methods_shared.harness_search.trials import read, save

CONFIG = Config({})


class ModularRSIRecord(RecordOperator):
    def annotate(self, child, ctx):
        root = ctx.run_dir / "mutate"
        included = {entry["module"]: entry for entry in read(root / "integrated.json", [])}
        rows = read(root / "modules.json", {})
        for module, row in rows.items():
            diff = root / module / "module.diff"
            row.update(
                genid=ctx.genid,
                parent=ctx.parent,
                integrated=included.get(module),
                diff=diff.read_text() if diff.is_file() else None,
                retained=module in included and child.get("valid_parent") is True,
            )
        save(ctx.run_dir / "record/modules.json", rows)
        return RecordResult(fields={"note": f"Integrated {len(included)} modules", "modular_rsi": list(included)})


if __name__ == "__main__":
    sdk.main(ModularRSIRecord, config_schema=CONFIG)
