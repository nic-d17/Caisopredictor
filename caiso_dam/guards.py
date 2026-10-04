"""The leakage tripwire. `assert_day_ahead_safe` raises when a price-derived source holds data at or
after the first instant a forecast may not see: the start of the target day for a day-ahead issue,
the end of the issue day for longer horizons. `predict` and the backtest call it after truncating
their inputs; the self-test checks that it fires."""

from __future__ import annotations

from datetime import date, timedelta

import pandas as pd

from caiso_dam.config import LA_TZ


def assert_day_ahead_safe(
    target: date, issue: date | None = None, **sources: pd.DataFrame | pd.Series | None
) -> None:
    """Horizon-aware leakage tripwire for predict/backtest time.

    Near horizon (issue=None): every price-derived source (LMP/MCC, gas, GHG)
    must contain nothing on or after the target PT day - everything strictly
    before it was published before the 10:00 PT D-1 bid (DAM prices for D-1
    publish on D-2; D-1 fuel indices publish by D-1 morning).

    Far horizon (issue=I): sources may contain nothing after the END of the
    issue day - deliveries through I are the most recent published at a
    morning-of-I issue. For k=1 the two boundaries coincide.

    ISO forecast series are exempt by construction - their vintages (SLD_FCST
    2DA, SLD_REN_FCST DAM) publish before the near-horizon bid.
    """
    boundary_day = target if issue is None else min(issue + timedelta(days=1), target)
    boundary = pd.Timestamp(f"{boundary_day}", tz=LA_TZ)
    for name, s in sources.items():
        if s is None or not len(s):
            continue
        latest = s.index.max()
        if latest >= boundary:
            raise AssertionError(
                f"leakage guard: source '{name}' contains data at {latest} "
                f">= allowed boundary {boundary} (issue={issue}, target={target}); "
                f"truncate before building features"
            )
