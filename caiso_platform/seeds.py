"""dbt seeds are also the configuration of the Python producers: one source of truth for which
strategies, assets and resources exist."""

from __future__ import annotations

import pandas as pd

from caiso_platform.paths import BuildContext, default_context


def read_seed(name: str, ctx: BuildContext | None = None) -> pd.DataFrame:
    ctx = ctx or default_context()
    return pd.read_csv(ctx.seeds_dir / f"{name}.csv")
