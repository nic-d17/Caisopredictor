"""Issue-time weather vintages. `select_issue_vintage` builds, from the previous-runs cache, the
weather a forecast issued at horizon k could have seen, and raises when k is outside 1..7 or a lead
is missing. It reads no file and makes no request, and is separate from `weather.py` so that
training, the backtest and replay use it without importing the network code."""

from __future__ import annotations

import numpy as np
import pandas as pd

from caiso_dam.config import LA_TZ, HOURLY_VARS, SEAM_UTC_HOUR, _all_sites


def select_issue_vintage(wx_prev: pd.DataFrame, horizon_days: int) -> pd.DataFrame:
    """Assemble an issue-legal plain var__site weather frame from the
    previous-runs cache for horizon k (the vintage tripwire lives here).

    Seam rule (provisional, availability-based - see HORIZON_AUDIT.md): rows
    with UTC stamp <= SEAM_UTC_HOUR of their own delivery day use lead k
    (implied init <= ~16:00 UTC on issue day I = T-k); later rows - including
    the PT-evening hours whose UTC stamps land on day T+1 - use lead k+1,
    whose init precedes the issue by a full day. k=7 has no lead-8: those
    rows ride lead 7 with a documented <=~15h init-freshness waiver.
    """
    k = int(horizon_days)
    if k < 1:
        raise AssertionError(f"vintage guard: horizon_days={k} must be >= 1")
    if k > 7:
        raise AssertionError(f"vintage guard: no previous-runs lead beyond 7 (k={k})")
    lead_hi = min(k + 1, 7)
    sites = [n for n, *_ in _all_sites()]
    for lead in {k, lead_hi}:
        missing = [f"{v}_previous_day{lead}__{n}" for v in HOURLY_VARS for n in sites
                   if f"{v}_previous_day{lead}__{n}" not in wx_prev.columns]
        if missing:
            raise AssertionError(f"vintage guard: cache lacks lead-{lead} columns, e.g. {missing[:2]}")
    if k == 7:
        print("[vintage] k=7 waiver: evening hours ride lead 7 (~<=15h init-freshness optimism)")

    idx = wx_prev.index
    pt_date = pd.Index(idx.tz_convert(LA_TZ).date)
    use_k = (pd.Index(idx.date) == pt_date) & (idx.hour <= SEAM_UTC_HOUR)
    out = {}
    for n in sites:  # site-major, matching _openmeteo_request's cache layout
        for v in HOURLY_VARS:
            a = wx_prev[f"{v}_previous_day{k}__{n}"].to_numpy()
            b = wx_prev[f"{v}_previous_day{lead_hi}__{n}"].to_numpy()
            out[f"{v}__{n}"] = np.where(use_k, a, b)
    return pd.DataFrame(out, index=idx)
