"""The daily CAISO Curtailed and Non-Operational Generators AM report: one workbook per day from
caiso.com, under either of its two URL forms, reduced to the `outages_daily.csv` cache. It is a
source apart from OASIS, with its own URLs and pacing. The outage features built from the cache live
in `features.py`, so feature code imports no network module."""

from __future__ import annotations

import io
import time
from datetime import date, timedelta
from pathlib import Path

import pandas as pd

from caiso_dam.config import OUTAGE_URL
from caiso_dam.cache import _save_cache, _load_cache
from caiso_dam.session import SESSION


def fetch_outages(start: date, end: date, data_dir: Path) -> pd.DataFrame:
    """Daily CAISO Curtailed/Non-Operational Generators AM report -> daily
    aggregates (outage_mw, outage_forced_mw for BA=CISO rows).

    Two URL eras: -YYYYMMDD.xlsx and -mon-dd-yyyy.xlsx (both verified live);
    each date tries both. Missing days are logged and skipped - the as-of
    alignment in build_outage_features falls back to the prior report.
    Schema (stable 2023..2026, header row 8): Resource ID/Name, Outage Type
    (Forced / Planned / Planned/Forced), Capacity (MW), Curtailed (MW), Zone,
    BA. 'Forced' includes Planned/Forced (anything with a forced component).
    """
    cache = data_dir / "outages_daily.csv"
    existing = _load_cache(cache)
    fetch_from = start
    if existing is not None and len(existing):
        fetch_from = (existing.index.max() + pd.Timedelta(days=1)).date()
    if fetch_from >= end:
        print(f"[outage] cache already covers through {existing.index.max():%Y-%m-%d}")
        return existing

    rows, missing = [], []
    d = fetch_from
    n_total = (end - fetch_from).days
    i = 0
    while d < end:
        i += 1
        df = None
        for slug in (f"{d:%Y%m%d}", f"{d:%b-%d-%Y}".lower()):
            try:
                r = SESSION.get(OUTAGE_URL.format(slug=slug), timeout=60)
                if r.ok and r.content[:2] == b"PK":
                    df = pd.read_excel(io.BytesIO(r.content), sheet_name=0, header=8)
                    break
            except Exception:  # noqa: BLE001 - try the other slug / skip the day
                pass
        if df is None or "Curtailed (MW)" not in df.columns:
            missing.append(str(d))
        else:
            sub = df[df["BA"].astype(str).str.strip().str.upper() == "CISO"]
            mw = pd.to_numeric(sub["Curtailed (MW)"], errors="coerce").fillna(0.0)
            forced = mw[sub["Outage Type"].astype(str).str.upper().str.contains("FORCED")]
            rows.append({"ts_utc": pd.Timestamp(d), "outage_mw": float(mw.sum()),
                         "outage_forced_mw": float(forced.sum())})
        if i % 50 == 0:
            print(f"[outage] {i}/{n_total} days ({d})")
        d += timedelta(days=1)
        time.sleep(1.2)

    if missing:
        print(f"[outage] {len(missing)} missing report days (prior-day fallback applies): "
              f"{missing[:5]}{'...' if len(missing) > 5 else ''}")
    new = pd.DataFrame(rows).set_index("ts_utc") if rows else pd.DataFrame()
    if new.empty and existing is None:
        raise RuntimeError("No outage reports could be fetched")
    new.index = pd.to_datetime(new.index, utc=True)
    out = new if existing is None else pd.concat([existing, new])
    out = out[~out.index.duplicated(keep="last")].sort_index()
    _save_cache(out, cache)
    print(f"[outage] cached {len(out):,} daily rows -> {cache}")
    return out
