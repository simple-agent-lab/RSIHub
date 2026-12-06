"""Greedy parent selection chooses the highest-scoring valid parent.

It is the default exploitative baseline recipe for score-driven evolution.
"""

from evolve.frozen import sdk
from evolve.frozen.config import string
from evolve.frozen.interfaces import ArchiveView, OperatorContext, SelectOperator, SelectResult
from library.select._config import SELECT_CONFIG

CONFIG = SELECT_CONFIG.extend(
    {
        "tie_break": string(
            choices=("first", "latest"),
            description="Tie-breaking policy among equal-scoring parents ('first' keeps earliest, 'latest' picks newest).",
        )
    }
)


class GreedySelect(SelectOperator):
    def pick(self, archive: ArchiveView, ctx: OperatorContext) -> SelectResult:
        parents = archive.valid_parents()
        if not parents:
            raise SystemExit("no valid parents")
        tie_break = ctx.config.get("tie_break", "first")
        if tie_break == "latest":
            _, chosen = max(
                enumerate(parents),
                key=lambda item: (float(item[1].get("score", float("-inf"))), item[0]),
            )
        else:
            chosen = max(parents, key=lambda row: float(row.get("score", float("-inf"))))
        return SelectResult(parents=[str(chosen["genid"])])


if __name__ == "__main__":
    sdk.main(GreedySelect, config_schema=CONFIG)
