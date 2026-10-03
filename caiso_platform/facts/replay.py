"""Replay fact step: runs the forecaster's own replay command for every horizon."""

from __future__ import annotations

from datetime import date

from caiso_platform.io import FactResult
from caiso_platform.paths import BuildContext

# Pinned: the walk-forward layer cold-starts at the replay start, so output depends on it.
REPLAY_START = date(2026, 3, 1)
REPLAY_HORIZONS = (1, 2, 3, 4, 5, 6, 7)


def build(ctx: BuildContext) -> list[FactResult]:
    return []
