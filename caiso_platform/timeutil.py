"""Pacific-time helpers.

The repo indexes hourly data by UTC and converts to America/Los_Angeles only to pick days and
to label hours. These functions are the Python side of that rule; dim_hour is the SQL side.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import date, timedelta

import pandas as pd

MARKET_TZ = "America/Los_Angeles"
BID_DEADLINE_HOUR_PT = 10


def pt_day_hours_utc(day: date) -> pd.DatetimeIndex:
    """UTC starts of the 23, 24 or 25 hours of one Pacific operating day."""
    start = pd.Timestamp(day).tz_localize(MARKET_TZ)
    end = pd.Timestamp(day + timedelta(days=1)).tz_localize(MARKET_TZ)
    return pd.date_range(start.tz_convert("UTC"), end.tz_convert("UTC"), freq="h", inclusive="left")


def bid_deadline_utc(target: date) -> pd.Timestamp:
    """10:00 Pacific on the day before delivery day `target`, as a UTC instant."""
    local = pd.Timestamp(target - timedelta(days=1)) + pd.Timedelta(hours=BID_DEADLINE_HOUR_PT)
    return local.tz_localize(MARKET_TZ).tz_convert("UTC")


def stamp_day_rows(
    target: date, he_pt: Sequence[int]
) -> tuple[list[int | None], list[pd.Timestamp | None]]:
    """(hour_seq, ts_utc) for the rows of one Pacific day, given in file order.

    The forecast, scorecard and replay files key rows by Pacific date and he_pt and carry no
    UTC stamp; he_pt repeats on the 25-hour day, so row order is the only disambiguator.
    A complete day maps by position (the rule `evaluate` uses). A partial day maps through
    he_pt when that is unambiguous. A partial 25-hour day cannot be resolved: nulls.
    """
    hours = pt_day_hours_utc(target)
    n = len(he_pt)
    if n == len(hours):
        return list(range(1, n + 1)), list(hours)
    he_all = [int(h) + 1 for h in hours.tz_convert(MARKET_TZ).hour]
    given = [int(h) for h in he_pt]
    if len(hours) != 25 and len(set(given)) == n and set(given) <= set(he_all):
        pos = {he: i for i, he in enumerate(he_all)}
        return [pos[h] + 1 for h in given], [hours[pos[h]] for h in given]
    return [None] * n, [None] * n


def complete_pt_days(index: pd.DatetimeIndex) -> list[date]:
    """Pacific dates for which every hour is present in a UTC hourly index."""
    pt_dates = pd.Index(index.tz_convert(MARKET_TZ).date)
    counts = pd.Series(1, index=pt_dates).groupby(level=0).sum()
    return [d for d, c in counts.items() if c == len(pt_day_hours_utc(d))]
