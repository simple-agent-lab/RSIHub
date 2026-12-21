"""Shared declarative config for selection operators."""

from evolve.frozen.config import Config, integer, string

SELECT_CONFIG = Config(
    {
        "seed": integer(default=0, description="Deterministic selection seed."),
        "select_source": string(
            choices=("best", "latest_valid"),
            description=(
                "Archive generation from which the driver checks out operators/select.py "
                "('latest_valid' uses the newest valid parent with fallback to best/gen/0; "
                "'best' uses the highest-scoring parent)."
            ),
        ),
    }
)
