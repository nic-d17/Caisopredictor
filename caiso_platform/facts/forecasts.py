"""Forecast-landing fact step.

Until the producer exists this writes empty, correctly typed files so the warehouse builds.
"""

from __future__ import annotations

from caiso_platform.io import FactResult, write_parquet
from caiso_platform.paths import BuildContext

TABLES = (
    "issued_forecasts",
    "scored_forecasts",
    "replay_forecasts",
)


def build(ctx: BuildContext) -> list[FactResult]:
    return [write_parquet(table, None, ctx) for table in TABLES]
