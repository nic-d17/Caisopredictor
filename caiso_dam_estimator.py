#!/usr/bin/env python3
"""
CAISO Day-Ahead Market (DAM) hourly price estimator driven by weather.

Idea: weather moves both sides of CAISO net load. Temperature drives demand
(AC load), irradiance drives solar output, and wind speed drives wind output.
Net load determines where you land on the supply stack, which sets the LMP.
So we learn a direct mapping from weather + calendar features to the hourly
DAM LMP at a trading hub, with quantile models (P10/P50/P90) because DAM
prices are skewed and spiky.

Commands
  selftest   Run the full pipeline on synthetic data (no network). Do this first.
  fetch      Download historical DAM LMPs (CAISO OASIS) and weather (Open-Meteo ERA5).
  train      Build features, fit quantile gradient boosting models, report validation stats.
  predict    Pull the weather forecast and estimate hourly DAM prices for a target date.
  evaluate   Score a saved forecast against published DAM actuals; append to the scorecard.
  backtest   Horizon-stratified backtest (k=1..7) with issue-time masking.
  replay     Replay a date range vs actuals with in/out-of-sample honesty labels.

Data sources (free, no API keys)
  CAISO OASIS   https://oasis.caiso.com/oasisapi/SingleZip  (PRC_LMP, market_run_id=DAM)
  Open-Meteo    https://archive-api.open-meteo.com/v1/archive  (ERA5 history)
                https://api.open-meteo.com/v1/forecast         (forecast)

Typical usage
  python caiso_dam_estimator.py selftest
  python caiso_dam_estimator.py fetch --start 2023-01-01
  python caiso_dam_estimator.py train
  python caiso_dam_estimator.py predict                 # tomorrow (LA time)
  python caiso_dam_estimator.py predict --date 2026-07-08
"""
from __future__ import annotations

import argparse
import io
import json
import sys
import time
import zipfile
from datetime import date, timedelta
from pathlib import Path

import joblib
import numpy as np
import pandas as pd
import requests

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

LA_TZ = "America/Los_Angeles"

# Trading hubs: TH_SP15_GEN-APND, TH_NP15_GEN-APND, TH_ZP26_GEN-APND.
# DLAPs also work, e.g. DLAP_SCE-APND, DLAP_PGAE-APND, DLAP_SDGE-APND.
DEFAULT_NODE = "TH_SP15_GEN-APND"

# (name, lat, lon, load weight). Rough weighting of CAISO demand centers.
LOAD_CITIES = [
    ("los_angeles", 34.05, -118.24, 0.34),
    ("san_diego", 32.72, -117.16, 0.14),
    ("san_jose", 37.34, -121.89, 0.20),
    ("sacramento", 38.58, -121.49, 0.16),
    ("fresno", 36.74, -119.79, 0.16),
]

# Major wind resource areas (10m wind speed used for train/predict consistency).
WIND_SITES = [
    ("tehachapi", 35.10, -118.30),
    ("altamont", 37.73, -121.65),
    ("san_gorgonio", 33.92, -116.55),
]

# Major utility-scale solar regions.
SOLAR_SITES = [
    ("mojave", 35.05, -118.15),
    ("desert_center", 33.71, -115.40),
    ("westlands", 36.30, -120.20),
]

HOURLY_VARS = [
    "temperature_2m",
    "relative_humidity_2m",
    "shortwave_radiation",
    "wind_speed_10m",
    "cloud_cover",
]

# Fuel regions whose Gas Price Index maps to the SoCal Citygate hub with
# Balancing Authority = CISO, per CAISO's fuelregion_electricregiondefinitions.xlsx
# (sheet "Fuel Region"). Non-GHG variants (Cap & Trade Credit = N): the carbon
# cost is carried separately by the GHG allowance feature, so the GHG-inclusive
# regions would double-count it. SP15 spans SCE + SDG&E territory.
GAS_FUEL_REGIONS = ["FRSCE1", "FRSDG1"]

OASIS_URL = "https://oasis.caiso.com/oasisapi/SingleZip"
OASIS_CHUNK_DAYS = 25          # PRC_LMP requests are capped at 31 days
OASIS_SLEEP_SECONDS = 5        # OASIS asks for at most one request every 5 s
ARCHIVE_LAG_DAYS = 7           # ERA5 archive trails realtime by ~5 days
HISTFCST_LAG_DAYS = 2          # Historical Forecast archive trails ~2 days

# Forecast-vintage weather (Previous Runs API). Full 35-variable archive floor
# probed at ~2024-01-25; Feb 2024 is the clean start. The seam hour is the
# PROVISIONAL issue-availability boundary: previous_dayN implies an init ~24N h
# before each valid time, and we treat inits up to 16:00 UTC (~09:00 PDT) on
# the issue day as available. Runs publish ~3-5h after init, so this is
# optimistic near the boundary - validated/adjusted via data/wx_snapshots
# comparisons (see HORIZON_AUDIT.md).
PREVRUN_START = date(2024, 2, 1)
PREVRUN_VARS = [f"{v}_previous_day{d}" for v in HOURLY_VARS for d in range(1, 8)]
SEAM_UTC_HOUR = 16

WEATHER_FEATURES = [
    "temp", "rh", "cloud", "cdd", "hdd",
    "rad_city", "rad_solar", "wind", "wind_pw",
    "tmax_day", "tmax_prev", "temp_lag24",
]
CALENDAR_FEATURES = [
    "hour", "dow", "month", "is_weekend", "is_holiday",
    "day_before_holiday", "day_after_holiday", "observed_holiday",
    "hour_sin", "hour_cos", "doy_sin", "doy_cos",
]
# Price lag/regime features anchor the model to the current price level so a
# structural shift (e.g. solar-duck deepening) doesn't leave weather-only
# predictions stranded in an old regime. vol_7d tracks recent spikiness and
# cong_share_7d how much of the LMP has been congestion, both lagged 24h.
LAG_FEATURES = ["lag_1d", "lag_7d", "roll7_mean", "neg_share_30d", "vol_7d", "cong_share_7d"]

# Strictly prior-day fuel and carbon prices (gas sets the marginal thermal
# cost; the GHG allowance price is the carbon adder on top of it).
FUEL_FEATURES = ["gas_lag1", "ghg_lag1"]

# CAISO's own day-ahead quantities. Vintages chosen for publication strictly
# before the 10:00 PT D-1 bid deadline, identical in training and predict:
#   load:  SLD_FCST market_run_id=2DA (published on D-2; the DAM-vintage load
#          forecast lands ~09:15 on D-1, too tight to rely on)
#   solar/wind: SLD_REN_FCST market_run_id=DAM - the only forecast vintage
#          OASIS carries; it is the *input* forecast to the DAM run, published
#          ~05:30-06:00 PT on D-1, before the bid deadline.
ISO_FEATURES = ["load_fc", "solar_fc", "wind_fc", "net_load_fc"]

# Generator outages from CAISO's daily Curtailed and Non-Operational
# Generators AM report (published ~08:30 PT, before the 10:00 issue, so the
# issue day's own report is legal; a missing morning report falls back to the
# prior available day via as-of alignment in build_outage_features).
# outage_anom_30d is the deviation of the FORCED series from its trailing
# 30-day mean - the planned component dominates maintenance seasonality.
OUTAGE_FEATURES = ["outage_mw", "outage_forced_mw", "outage_anom_30d"]

FEATURES = (WEATHER_FEATURES + CALENDAR_FEATURES + LAG_FEATURES + FUEL_FEATURES
            + ISO_FEATURES + OUTAGE_FEATURES)

# Far-horizon feature set (D+2 and beyond): issue-relative price features.
# For a target day T issued at horizon k, the last published delivery day is
# the issue day I = T-k (DAM prices for day X publish ~13:00 PT on X-1), so
# lag_recent reads the same PT hour on I and the regime windows end at I.
# horizon_days lets one model serve k = 2..7 (k=2 is reachable at predict via
# the near-source fallback and scored by the backtest, so it must be in the
# trained support); training samples each historical day at every horizon.
ISSUE_PRICE_FEATURES = ["lag_recent", "roll7_iss", "neg_share_30d_iss"]
FAR_FEATURES = (WEATHER_FEATURES + CALENDAR_FEATURES + ISSUE_PRICE_FEATURES
                + ["horizon_days"] + OUTAGE_FEATURES)
FAR_TRAIN_HORIZONS = range(2, 8)

SESSION = requests.Session()
SESSION.headers.update({"User-Agent": "caiso-dam-estimator/0.1"})


# ---------------------------------------------------------------------------
# Small cache helpers (CSV keeps dependencies light)
# ---------------------------------------------------------------------------

def _save_cache(df: pd.DataFrame, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    df.to_csv(path, index_label="ts_utc")


def load_cache(path: Path) -> pd.DataFrame | None:
    """Public alias used by battery_sim.py (library consumers)."""
    return _load_cache(path)


def _load_cache(path: Path) -> pd.DataFrame | None:
    if not path.exists():
        return None
    df = pd.read_csv(path, index_col="ts_utc")
    df.index = pd.to_datetime(df.index, utc=True)
    return df.sort_index()


# ---------------------------------------------------------------------------
# CAISO OASIS: historical DAM LMPs
# ---------------------------------------------------------------------------

def _oasis_chunk(extra_params: dict, start_d: date, end_d: date) -> pd.DataFrame:
    """One OASIS request, [start_d, end_d) in UTC. Returns the raw CSV frame."""
    params = {
        "startdatetime": f"{start_d:%Y%m%d}T00:00-0000",
        "enddatetime": f"{end_d:%Y%m%d}T00:00-0000",
        "resultformat": "6",
        **extra_params,
    }
    last_err: Exception | None = None
    for attempt in range(4):
        try:
            # Reports for older data (near the ~39-month retention edge) are
            # generated on demand server-side and can take 2-3 minutes.
            r = SESSION.get(OASIS_URL, params=params, timeout=600)
            r.raise_for_status()
            zf = zipfile.ZipFile(io.BytesIO(r.content))
            name = zf.namelist()[0]
            if name.lower().endswith(".xml"):
                snippet = zf.read(name)[:400].decode(errors="replace")
                raise RuntimeError(f"OASIS returned an error document: {snippet}")
            return pd.read_csv(zf.open(name))
        except Exception as e:  # noqa: BLE001 - retry on anything, OASIS is flaky
            last_err = e
            if attempt < 3:
                time.sleep(10 * (attempt + 1))
    raise RuntimeError(f"OASIS request failed after retries: {last_err}")


def _parse_oasis_lmp(raw: pd.DataFrame) -> pd.DataFrame:
    """Extract total LMP and congestion (MCC) series (UTC index) from a PRC_LMP CSV."""
    value_col = next((c for c in ("MW", "VALUE", "PRC") if c in raw.columns), None)
    if value_col is None or "INTERVALSTARTTIME_GMT" not in raw.columns:
        raise RuntimeError(f"Unexpected OASIS CSV columns: {list(raw.columns)}")
    out = {}
    for lmp_type, item, col in (("LMP", "LMP_PRC", "lmp"), ("MCC", "LMP_CONG_PRC", "mcc")):
        if "LMP_TYPE" in raw.columns:
            df = raw[raw["LMP_TYPE"] == lmp_type]
        else:
            df = raw[raw["XML_DATA_ITEM"].astype(str).str.contains(item)]
        ts = pd.to_datetime(df["INTERVALSTARTTIME_GMT"], utc=True)
        s = pd.Series(pd.to_numeric(df[value_col], errors="coerce").values, index=ts, name=col)
        out[col] = s[~s.index.duplicated(keep="last")].sort_index()
    return pd.DataFrame(out)


def _fetch_oasis_cached(
    cache: Path, extra_params: dict, parse, start: date, end: date, label: str
) -> pd.DataFrame:
    """Chunked/throttled OASIS download for [start, end), incrementally extending
    the local cache. `parse` maps a raw OASIS CSV frame to a UTC-indexed frame."""
    existing = _load_cache(cache)
    fetch_from = start
    if existing is not None and len(existing):
        # Always resume from the cache end, even if `start` is later: skipping
        # ahead would save a series with an interior hole that incremental
        # fetches (which only ever extend forward) could never repair.
        fetch_from = (existing.index.max() + pd.Timedelta(hours=1)).date()
    if fetch_from >= end:
        print(f"[{label}] cache already covers through {existing.index.max():%Y-%m-%d %H:%M} UTC")
        return existing

    chunks = [] if existing is None else [existing]
    d = fetch_from
    n_req = int(np.ceil((end - fetch_from).days / OASIS_CHUNK_DAYS))
    i = 0
    while d < end:
        d2 = min(d + timedelta(days=OASIS_CHUNK_DAYS), end)
        i += 1
        print(f"[{label}] OASIS {d} -> {d2}  ({i}/{n_req})")
        chunks.append(parse(_oasis_chunk(extra_params, d, d2)))
        d = d2
        if d < end:
            time.sleep(OASIS_SLEEP_SECONDS)

    out = pd.concat(chunks).sort_index()
    out = out[~out.index.duplicated(keep="last")]
    _save_cache(out, cache)
    print(f"[{label}] cached {len(out):,} rows -> {cache}")
    return out


def fetch_dam_lmp(node: str, start: date, end: date, data_dir: Path) -> pd.DataFrame:
    """Download DAM LMPs for [start, end), incrementally extending the local cache."""
    params = {"queryname": "PRC_LMP", "market_run_id": "DAM", "node": node, "version": "12"}
    return _fetch_oasis_cached(
        data_dir / f"lmp_{node}.csv", params, _parse_oasis_lmp, start, end, "lmp",
    )


def _parse_gas(raw: pd.DataFrame) -> pd.DataFrame:
    df = raw[raw["FUEL_REGION_ID"].isin(GAS_FUEL_REGIONS)]
    ts = pd.to_datetime(df["INTERVALSTARTTIME_GMT"], utc=True)
    s = pd.Series(pd.to_numeric(df["PRC"], errors="coerce").values, index=ts)
    s = s.groupby(level=0).mean()  # average the two SoCal Citygate regions
    return s.sort_index().to_frame("gas")


def _parse_ghg(raw: pd.DataFrame) -> pd.DataFrame:
    ts = pd.to_datetime(raw["INTERVALSTARTTIME_GMT"], utc=True)
    s = pd.Series(pd.to_numeric(raw["GHG_PRC_IDX"], errors="coerce").values, index=ts, name="ghg")
    return s[~s.index.duplicated(keep="last")].sort_index().to_frame("ghg")


def fetch_gas_prices(start: date, end: date, data_dir: Path) -> pd.DataFrame:
    params = {"queryname": "PRC_FUEL", "version": "1",
              "fuel_region_id": ",".join(GAS_FUEL_REGIONS)}
    return _fetch_oasis_cached(data_dir / "gas_socal_citygate.csv", params,
                               _parse_gas, start, end, "gas")


def fetch_ghg_prices(start: date, end: date, data_dir: Path) -> pd.DataFrame:
    params = {"queryname": "PRC_GHG_ALLOWANCE", "version": "1"}
    return _fetch_oasis_cached(data_dir / "ghg_allowance.csv", params,
                               _parse_ghg, start, end, "ghg")


def _parse_load_fc(raw: pd.DataFrame) -> pd.DataFrame:
    df = raw[raw["TAC_AREA_NAME"] == "CA ISO-TAC"]
    ts = pd.to_datetime(df["INTERVALSTARTTIME_GMT"], utc=True)
    s = pd.Series(pd.to_numeric(df["MW"], errors="coerce").values, index=ts, name="load_fc")
    return s[~s.index.duplicated(keep="last")].sort_index().to_frame("load_fc")


def _parse_ren_fc(raw: pd.DataFrame) -> pd.DataFrame:
    df = raw[raw["TRADING_HUB"] == "SP15"]
    ts = pd.to_datetime(df["INTERVALSTARTTIME_GMT"], utc=True)
    out = {}
    for rtype, col in (("Solar", "solar_fc"), ("Wind", "wind_fc")):
        sub = df[df["RENEWABLE_TYPE"] == rtype]
        s = pd.Series(pd.to_numeric(sub["MW"], errors="coerce").values,
                      index=ts[df["RENEWABLE_TYPE"] == rtype], name=col)
        out[col] = s[~s.index.duplicated(keep="last")].sort_index()
    return pd.DataFrame(out)


OUTAGE_URL = "https://www.caiso.com/documents/curtailed-non-operational-generator-am-report-{slug}.xlsx"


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


def build_outage_features(outages: pd.DataFrame, index: pd.DatetimeIndex,
                          horizon_days: int) -> pd.DataFrame:
    """As-of-issue outage state for each target row.

    The AM report of issue day I = T - horizon_days publishes ~08:30 PT,
    before the 10:00 issue, so I's own report is legal. If I's report is
    missing, the prior available day's values stand in (forward-fill), capped
    at 3 days of staleness — beyond that the features go NaN and the caller's
    fallback/refusal logic applies.
    outage_anom_30d = forced - trailing-30-day mean of forced, both as of I.
    """
    daily = outages.copy()
    daily.index = pd.Index(daily.index.date)
    la_date = pd.Series(index.tz_convert(LA_TZ).date, index=index)
    issue = la_date - timedelta(days=horizon_days)
    end = max(max(daily.index), issue.max())
    full = pd.Index(pd.date_range(min(daily.index), end, freq="D").date)
    filled = daily.reindex(full).ffill(limit=3)
    roll30 = filled["outage_forced_mw"].rolling(30, min_periods=15).mean()
    F = pd.DataFrame(index=index)
    F["outage_mw"] = issue.map(pd.Series(filled["outage_mw"].to_numpy(), index=full))
    F["outage_forced_mw"] = issue.map(pd.Series(filled["outage_forced_mw"].to_numpy(), index=full))
    F["outage_anom_30d"] = issue.map(
        pd.Series((filled["outage_forced_mw"] - roll30).to_numpy(), index=full))
    return F


def fetch_load_forecast(start: date, end: date, data_dir: Path) -> pd.DataFrame:
    params = {"queryname": "SLD_FCST", "version": "1", "market_run_id": "2DA"}
    return _fetch_oasis_cached(data_dir / "load_fc_2da.csv", params,
                               _parse_load_fc, start, end, "load_fc")


def fetch_ren_forecast(start: date, end: date, data_dir: Path) -> pd.DataFrame:
    params = {"queryname": "SLD_REN_FCST", "version": "1", "market_run_id": "DAM"}
    return _fetch_oasis_cached(data_dir / "ren_fc_dam_SP15.csv", params,
                               _parse_ren_fc, start, end, "ren_fc")


# ---------------------------------------------------------------------------
# Open-Meteo: historical (ERA5) and forecast weather
# ---------------------------------------------------------------------------

def _all_sites() -> list[tuple[str, float, float]]:
    return [(n, la, lo) for n, la, lo, _ in LOAD_CITIES] + WIND_SITES + SOLAR_SITES


def _openmeteo_request(base_url: str, extra: dict, hourly_vars: list[str] | None = None) -> pd.DataFrame:
    sites = _all_sites()
    hourly_vars = HOURLY_VARS if hourly_vars is None else hourly_vars
    params = {
        "latitude": ",".join(f"{la:.4f}" for _, la, _ in sites),
        "longitude": ",".join(f"{lo:.4f}" for _, _, lo in sites),
        "hourly": ",".join(hourly_vars),
        "timezone": "UTC",
        "wind_speed_unit": "ms",
        **extra,
    }
    last_err: Exception | None = None
    for attempt in range(4):
        try:
            r = SESSION.get(base_url, params=params, timeout=120)
            r.raise_for_status()
            js = r.json()
            break
        except Exception as e:  # noqa: BLE001 - transient 429/5xx during multi-chunk backfills
            last_err = e
            if attempt < 3:
                time.sleep(5 * (attempt + 1))
    else:
        raise RuntimeError(f"Open-Meteo request failed after retries: {last_err}")
    if isinstance(js, dict):
        js = [js]
    frames = []
    for (name, _, _), blob in zip(sites, js):
        h = blob["hourly"]
        idx = pd.to_datetime(h["time"], utc=True)
        frames.append(pd.DataFrame({f"{v}__{name}": h[v] for v in hourly_vars}, index=idx))
    wx = pd.concat(frames, axis=1)
    return wx[~wx.index.duplicated(keep="last")].sort_index()


def _fetch_openmeteo_cached(
    cache: Path, base_url: str, hourly_vars: list[str], start: date, end: date,
    chunk_days: int, label: str,
) -> pd.DataFrame:
    """Chunked incremental Open-Meteo download, mirroring the OASIS cache pattern."""
    existing = _load_cache(cache)
    fetch_from = start
    if existing is not None and len(existing):
        fetch_from = (existing.index.max() + pd.Timedelta(hours=1)).date()
    if fetch_from >= end:
        print(f"[{label}] cache already covers through {existing.index.max():%Y-%m-%d %H:%M} UTC")
        return existing

    chunks = [] if existing is None else [existing]
    d = fetch_from
    while d < end:
        d2 = min(d + timedelta(days=chunk_days), end)
        print(f"[{label}] Open-Meteo {d} -> {d2}")
        chunks.append(_openmeteo_request(
            base_url,
            {"start_date": f"{d:%Y-%m-%d}", "end_date": f"{d2 - timedelta(days=1):%Y-%m-%d}"},
            hourly_vars,
        ))
        d = d2
        if d < end:
            time.sleep(1)

    wx = pd.concat(chunks).sort_index()
    wx = wx[~wx.index.duplicated(keep="last")]
    _save_cache(wx, cache)
    print(f"[{label}] cached {len(wx):,} hourly rows x {wx.shape[1]} columns -> {cache}")
    return wx


def fetch_weather_history(start: date, end: date, data_dir: Path) -> pd.DataFrame:
    """ERA5 reanalysis for [start, end), chunked by year, incrementally cached."""
    return _fetch_openmeteo_cached(
        data_dir / "weather_history.csv", "https://archive-api.open-meteo.com/v1/archive",
        HOURLY_VARS, start, end, 365, "wx",
    )


def fetch_weather_histfcst(start: date, end: date, data_dir: Path) -> pd.DataFrame:
    """Archived operational forecasts (~day-1 lead splice), all 5 vars to Apr 2023.

    Used only as the low-weight pre-Feb-2024 splice in the near training set;
    it is uniformly FRESHER than serve leads (0-24h vs 19-42h), so it must not
    dominate training or supply comparison holdout inputs.
    """
    return _fetch_openmeteo_cached(
        data_dir / "weather_histfcst.csv", "https://historical-forecast-api.open-meteo.com/v1/forecast",
        HOURLY_VARS, start, end, 365, "wxh",
    )


def fetch_weather_prevrun(start: date, end: date, data_dir: Path) -> pd.DataFrame:
    """Previous Runs archive: lead-specific vintages, all 5 vars x leads 1..7.

    One cache with lead-suffixed columns (385 series) - a single resume pointer
    keeps every lead's coverage aligned. 75-day chunks keep responses modest.
    """
    return _fetch_openmeteo_cached(
        data_dir / "weather_prevrun.csv", "https://previous-runs-api.open-meteo.com/v1/forecast",
        PREVRUN_VARS, start, end, 75, "wxp",
    )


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


def fetch_weather_forecast(forecast_days: int = 7, past_days: int = 2) -> pd.DataFrame:
    return _openmeteo_request(
        "https://api.open-meteo.com/v1/forecast",
        {"forecast_days": int(forecast_days), "past_days": int(past_days)},
    )


# ---------------------------------------------------------------------------
# Feature engineering (shared by train and predict)
# ---------------------------------------------------------------------------

def build_features(wx: pd.DataFrame) -> pd.DataFrame:
    """Turn the wide per-site weather frame into model features (UTC hourly index)."""
    import holidays as _holidays

    X = pd.DataFrame(index=wx.index)
    wsum = sum(w for *_, w in LOAD_CITIES)

    def city_wavg(var: str) -> pd.Series:
        return sum(wx[f"{var}__{n}"] * w for n, _, _, w in LOAD_CITIES) / wsum

    temp = city_wavg("temperature_2m")
    X["temp"] = temp
    X["rh"] = city_wavg("relative_humidity_2m")
    X["cloud"] = city_wavg("cloud_cover")
    X["rad_city"] = city_wavg("shortwave_radiation")

    # Degree measures around comfort band (deg C)
    X["cdd"] = (temp - 18.0).clip(lower=0.0)
    X["hdd"] = (15.0 - temp).clip(lower=0.0)

    # Renewable supply proxies
    X["rad_solar"] = wx[[f"shortwave_radiation__{n}" for n, _, _ in SOLAR_SITES]].mean(axis=1)
    ws = wx[[f"wind_speed_10m__{n}" for n, _, _ in WIND_SITES]].mean(axis=1)
    X["wind"] = ws
    X["wind_pw"] = (ws.clip(0.0, 15.0) / 15.0) ** 3  # crude turbine power curve

    # Heat persistence: today's and yesterday's daily max temp (LA calendar days)
    la_idx = X.index.tz_convert(LA_TZ)
    la_date = pd.Series(la_idx.date, index=X.index)
    X["tmax_day"] = temp.groupby(la_date).transform("max")
    daily_max = temp.groupby(la_date).max()
    prev_map = daily_max.shift(1)
    X["tmax_prev"] = la_date.map(prev_map)
    X["temp_lag24"] = temp.shift(24)

    # Calendar
    X["hour"] = la_idx.hour
    X["dow"] = la_idx.dayofweek
    X["month"] = la_idx.month
    X["is_weekend"] = (X["dow"] >= 5).astype(int)
    years = range(la_idx.min().year, la_idx.max().year + 1)
    hols = _holidays.country_holidays("US", subdiv="CA", years=years)
    X["is_holiday"] = la_date.map(lambda d: int(d in hols))
    # Adjacency: bridge days behave holiday-ish; observed celebrations (e.g.
    # July 3rd when the 4th is a Saturday) shift load without being the date.
    X["day_before_holiday"] = la_date.map(lambda d: int((d + timedelta(days=1)) in hols))
    X["day_after_holiday"] = la_date.map(lambda d: int((d - timedelta(days=1)) in hols))
    X["observed_holiday"] = la_date.map(
        lambda d: int("observed" in str(hols.get(d, "")).lower())
    )

    X["hour_sin"] = np.sin(2 * np.pi * X["hour"] / 24.0)
    X["hour_cos"] = np.cos(2 * np.pi * X["hour"] / 24.0)
    doy = la_idx.dayofyear
    X["doy_sin"] = np.sin(2 * np.pi * doy / 365.25)
    X["doy_cos"] = np.cos(2 * np.pi * doy / 365.25)
    return X


def build_lag_features(lmp: pd.Series | pd.DataFrame, index: pd.DatetimeIndex) -> pd.DataFrame:
    """Price lag/regime features on an hourly UTC index, shared by train and predict.

    All shifts are absolute-hour moves on the UTC index, so DST never skews them.
    Everything is lagged >= 24 h: for a target date D bid day-ahead, lag_1d uses
    D-1 and lag_7d uses D-7, both published before the DAM bid deadline, and the
    rolling stats end no later than hour t of D-1.

    Accepts the lmp cache frame (lmp + mcc columns) or a bare price Series
    (cong_share_7d is NaN without the congestion component).
    """
    if isinstance(lmp, pd.DataFrame):
        s = lmp["lmp"].sort_index()
        mcc = lmp["mcc"].sort_index() if "mcc" in lmp.columns else None
    else:
        s, mcc = lmp.sort_index(), None
    L = pd.DataFrame(index=index)
    L["lag_1d"] = s.shift(freq="24h").reindex(index)
    L["lag_7d"] = s.shift(freq="168h").reindex(index)
    # Trailing stats over full windows only (min_periods = window hours), then
    # shifted 24 h so the value at t summarizes (t-24h-window, t-24h].
    roll7 = s.rolling("7D", min_periods=168).mean()
    L["roll7_mean"] = roll7.shift(freq="24h").reindex(index)
    neg = s.lt(0.0).astype(float).mask(s.isna())  # NaN prices stay NaN, not "not negative"
    neg30 = neg.rolling("30D", min_periods=720).mean()
    L["neg_share_30d"] = neg30.shift(freq="24h").reindex(index)
    L["vol_7d"] = s.rolling("7D", min_periods=168).std().shift(freq="24h").reindex(index)
    if mcc is not None:
        # Ratio of rolling means (not mean of ratios): per-hour |MCC|/|LMP|
        # explodes when the LMP crosses zero.
        num = mcc.abs().rolling("7D", min_periods=168).mean()
        den = s.abs().rolling("7D", min_periods=168).mean().clip(lower=1.0)
        L["cong_share_7d"] = (num / den).shift(freq="24h").reindex(index)
    else:
        L["cong_share_7d"] = np.nan
    return L


def build_issue_lag_features(
    lmp: pd.Series | pd.DataFrame, index: pd.DatetimeIndex, horizon_days: int
) -> pd.DataFrame:
    """Issue-relative price features for far horizons.

    For a target row on PT delivery day T, the issue day is I = T - horizon_days
    and every value reads deliveries <= I only (published by the morning of I):
    lag_recent is the same PT-hour price on I - the freshest published delivery
    at issue - and the regime windows cover the 7 / 30 delivery days ending at
    I. Availability is bounded analytically by the lookup keys (day <= I), so
    the builder is horizon-safe on full history in training; predict still
    truncates and asserts as a tripwire.
    """
    s = (lmp["lmp"] if isinstance(lmp, pd.DataFrame) else lmp).sort_index()
    pt = s.index.tz_convert(LA_TZ)
    pt_date = pd.Index(pt.date)
    by_day_hour = dict(zip(zip(pt_date, pt.hour), s.to_numpy()))  # last wins on DST dupes

    daily_mean = s.groupby(pt_date).mean()
    daily_neg = s.lt(0.0).astype(float).mask(s.isna()).groupby(pt_date).mean()
    roll7 = daily_mean.rolling(7, min_periods=7).mean()
    neg30 = daily_neg.rolling(30, min_periods=30).mean()

    tgt_pt = index.tz_convert(LA_TZ)
    issue_day = [d - timedelta(days=horizon_days) for d in tgt_pt.date]
    F = pd.DataFrame(index=index)
    F["lag_recent"] = [by_day_hour.get((d, h), np.nan) for d, h in zip(issue_day, tgt_pt.hour)]
    F["roll7_iss"] = pd.Series(issue_day, index=index).map(roll7)
    F["neg_share_30d_iss"] = pd.Series(issue_day, index=index).map(neg30)
    F["horizon_days"] = horizon_days
    return F


def build_far_dataset(far_wx_by_k: dict[int, pd.DataFrame], lmp: pd.DataFrame,
                      outages: pd.DataFrame | None = None) -> pd.DataFrame:
    """Horizon-sampled far training set: per horizon k, that horizon's weather
    frame joined with issue-relative price (and outage) features. Shared by
    cmd_train and selftest so the lead plumbing is exercised offline."""
    frames = []
    for k, wxk in sorted(far_wx_by_k.items()):
        Xk = build_features(wxk)
        Xk = Xk.join(build_issue_lag_features(lmp, Xk.index, horizon_days=k))
        if outages is not None:
            Xk = Xk.join(build_outage_features(outages, Xk.index, horizon_days=k))
        frames.append(Xk.join(lmp["lmp"], how="inner"))
    return pd.concat(frames).sort_index()


def build_iso_features(load_fc: pd.Series, solar_fc: pd.Series, wind_fc: pd.Series,
                       index: pd.DatetimeIndex) -> pd.DataFrame:
    """CAISO day-ahead quantities aligned to the target hour (they are forecasts
    FOR hour t published before the bid, so no shift is applied)."""
    I = pd.DataFrame(index=index)
    I["load_fc"] = load_fc.reindex(index)
    I["solar_fc"] = solar_fc.reindex(index)
    I["wind_fc"] = wind_fc.reindex(index)
    I["net_load_fc"] = I["load_fc"] - I["solar_fc"] - I["wind_fc"]
    return I


def build_fuel_features(gas: pd.Series, ghg: pd.Series, index: pd.DatetimeIndex) -> pd.DataFrame:
    """gas_lag1 / ghg_lag1: strictly the prior LA-day's daily value.

    The value for LA day X lands on rows of day X+1, so target-day rows only
    ever read prices already published before the day-ahead bid.
    """
    F = pd.DataFrame(index=index)
    la_date = pd.Series(index.tz_convert(LA_TZ).date, index=index)
    for name, s in (("gas", gas), ("ghg", ghg)):
        if s is None or not len(s):
            F[f"{name}_lag1"] = np.nan
            continue
        daily = s.groupby(pd.Index(s.index.tz_convert(LA_TZ).date)).mean()
        full = pd.Series(daily.values, index=pd.DatetimeIndex(pd.to_datetime(daily.index)))
        # GHG allowance updates sparsely; gas can skip days -> forward-fill.
        full = full.reindex(pd.date_range(full.index.min(), full.index.max(), freq="D")).ffill()
        lag = full.shift(1, freq="D")  # day X's value becomes usable on day X+1
        F[f"{name}_lag1"] = la_date.map(pd.Series(lag.values, index=lag.index.date))
    return F


# ---------------------------------------------------------------------------
# Training
# ---------------------------------------------------------------------------

def _make_model(quantile: float):
    from sklearn.ensemble import HistGradientBoostingRegressor

    return HistGradientBoostingRegressor(
        loss="quantile",
        quantile=quantile,
        max_iter=500,
        learning_rate=0.06,
        max_leaf_nodes=63,
        min_samples_leaf=35,
        l2_regularization=1.0,
        random_state=0,
    )


def train_models(
    dataset: pd.DataFrame,
    val_days: int = 90,
    calib_days: int = 90,
    features: list[str] | None = None,
    label: str = "near",
) -> tuple[dict, dict]:
    """dataset: feature columns + 'lmp'. Returns (models_by_quantile, metrics).

    Split-conformal band calibration: the last `calib_days` of the training
    window are held out from fitting; conformity scores E = max(p10-y, y-p90)
    on that set give an 80th-percentile widening applied to both bounds at
    predict time (stored in metrics['conformal_widen']).
    """
    features = FEATURES if features is None else features
    df = dataset.dropna(subset=features + ["lmp"]).sort_index()
    min_days = val_days + calib_days + 60  # holdouts plus a sane fit minimum
    if len(df) < 24 * min_days:
        raise RuntimeError(
            f"Only {len(df)} rows after joining; need >= {min_days} days "
            f"({val_days} validation + {calib_days} calibration + 60 fit). "
            f"Fetch more history first."
        )

    cutoff = df.index.max() - pd.Timedelta(days=val_days)
    tr, va = df[df.index <= cutoff], df[df.index > cutoff]
    calib_cutoff = cutoff - pd.Timedelta(days=calib_days)
    fit, cal = tr[tr.index <= calib_cutoff], tr[tr.index > calib_cutoff]
    print(
        f"[train:{label}] {len(fit):,} fit rows through {calib_cutoff:%Y-%m-%d}, "
        f"{len(cal):,} calibration rows, {len(va):,} validation rows"
    )

    # Recency weighting: influence halves every 180 days of age, so the models
    # track the current price regime instead of averaging over three years.
    age_fit = (fit.index.max() - fit.index).total_seconds() / 86400.0
    w_fit = np.asarray(0.5 ** (age_fit / 180.0))
    age_full = (tr.index.max() - tr.index).total_seconds() / 86400.0
    w_full = np.asarray(0.5 ** (age_full / 180.0))

    # Only the interval models (P10/P90) are fit without the calibration window
    # — conformity scores use just those bounds. The P50 point forecast never
    # enters the scores, so it trains on the full window and pays no MAE cost.
    models = {}
    for q, frame, w in ((0.1, fit, w_fit), (0.5, tr, w_full), (0.9, fit, w_fit)):
        print(f"[train:{label}] fitting quantile {q:.2f} model on {len(frame):,} rows")
        m = _make_model(q)
        m.fit(frame[features], frame["lmp"], sample_weight=w)
        models[q] = m

    # Conformity scores on the held-out calibration window.
    y_cal = cal["lmp"].to_numpy()
    p10_cal = models[0.1].predict(cal[features])
    p90_cal = models[0.9].predict(cal[features])
    scores = np.maximum(p10_cal - y_cal, y_cal - p90_cal)
    widen = float(np.quantile(scores, 0.80))
    print(
        f"[train:{label}] conformal: {len(cal):,} calib scores, raw calib coverage "
        f"{np.mean((y_cal >= p10_cal) & (y_cal <= p90_cal)):.0%}, "
        f"80th-pct widening {widen:+.2f} $/MWh per bound"
    )

    p10 = models[0.1].predict(va[features])
    p50 = models[0.5].predict(va[features])
    p90 = models[0.9].predict(va[features])
    y = va["lmp"].to_numpy()
    cov_pre = float(np.mean((y >= np.minimum(p10, p50)) & (y <= np.maximum(p90, p50))))
    cov_post = float(
        np.mean((y >= np.minimum(p10 - widen, p50)) & (y <= np.maximum(p90 + widen, p50)))
    )

    # Same hour last week, via a time shift on the deduplicated series: the far
    # dataset repeats each timestamp once per horizon, where a positional shift
    # would silently misalign.
    lmp_ser = dataset["lmp"][~dataset.index.duplicated(keep="first")].sort_index()
    naive = lmp_ser.shift(freq="168h").reindex(va.index).to_numpy()
    mask = ~np.isnan(naive)

    # Fit-period P50 reference: what the point forecast would cost if it also
    # gave up the calibration window (reported for transparency).
    m_ref = _make_model(0.5)
    m_ref.fit(fit[features], fit["lmp"], sample_weight=w_fit)
    mae_fitonly = float(np.mean(np.abs(y - m_ref.predict(va[features]))))

    metrics = {
        "val_start": str(va.index.min()),
        "val_end": str(va.index.max()),
        "train_cutoff": str(cutoff),  # P50 trains through here; later rows are OOS
        "mae_p50": float(np.mean(np.abs(y - p50))),
        "rmse_p50": float(np.sqrt(np.mean((y - p50) ** 2))),
        "band_coverage_precal": cov_pre,
        "band_coverage_p10_p90": cov_post,
        "conformal_widen": widen,
        "bias_p50": float(np.mean(p50 - y)),
        "mae_p50_fit_only_ref": mae_fitonly,
        "mae_naive_weekly": float(np.mean(np.abs(y[mask] - naive[mask]))) if mask.any() else float("nan"),
    }

    # Lags-only reference (no weather, same data/weights as the shipped P50):
    # quantifies what weather adds beyond regime anchoring. Near set only.
    if all(f in features for f in LAG_FEATURES):
        lags_only = LAG_FEATURES + CALENDAR_FEATURES
        m_lo = _make_model(0.5)
        m_lo.fit(tr[lags_only], tr["lmp"], sample_weight=w_full)
        p50_lo = m_lo.predict(va[lags_only])
        metrics["mae_lags_only"] = float(np.mean(np.abs(y - p50_lo)))
        metrics["rmse_lags_only"] = float(np.sqrt(np.mean((y - p50_lo) ** 2)))

    print(
        f"[train:{label}] validation MAE {metrics['mae_p50']:.2f} $/MWh | RMSE {metrics['rmse_p50']:.2f} "
        f"| coverage {cov_pre:.0%} -> {cov_post:.0%} (pre -> post calibration) "
        f"| bias {metrics['bias_p50']:+.2f} "
        f"| weekly-persistence MAE {metrics['mae_naive_weekly']:.2f}"
    )
    extra = ""
    if "mae_lags_only" in metrics:
        extra = (f" | lags-only MAE {metrics['mae_lags_only']:.2f}"
                 f" | weather adds {metrics['mae_lags_only'] - metrics['mae_p50']:+.2f} MAE")
    print(
        f"[train:{label}] P50 without calib window would be MAE {mae_fitonly:.2f} "
        f"(shipped full-train P50 saves {mae_fitonly - metrics['mae_p50']:+.2f}){extra}"
    )
    if label == "near":  # formal gates apply to the day-ahead bundle
        gates = [
            ("beats weekly-persistence MAE", metrics["mae_p50"] < metrics["mae_naive_weekly"]),
            ("post-calibration coverage in [70%, 95%]", 0.70 <= cov_post <= 0.95),
            ("|bias| < 2 $/MWh", abs(metrics["bias_p50"]) < 2.0),
        ]
        for name, ok in gates:
            print(f"[gates] {'PASS' if ok else 'FAIL'}: {name}")
    return models, metrics


def run_ablation(dataset: pd.DataFrame, val_days: int) -> tuple[list[str], dict | None, dict | None]:
    """Cumulative ablation ladder in commit order, one fresh conformal
    calibration per row. Returns (kept_features, models, metrics) for the
    shipped near bundle; models/metrics are None if a retrain is needed."""
    cal_base = [c for c in CALENDAR_FEATURES
                if c not in ("day_before_holiday", "day_after_holiday", "observed_holiday")]
    lag4 = ["lag_1d", "lag_7d", "roll7_mean", "neg_share_30d"]
    g3 = ["vol_7d", "cong_share_7d", "day_before_holiday", "day_after_holiday", "observed_holiday"]
    ladder = [
        ("lags-only", None, lag4 + cal_base),
        ("lags+weather", None, lag4 + cal_base + WEATHER_FEATURES),
        ("+fuel/carbon", FUEL_FEATURES, lag4 + cal_base + WEATHER_FEATURES + FUEL_FEATURES),
        ("+ISO forecasts", ISO_FEATURES,
         lag4 + cal_base + WEATHER_FEATURES + FUEL_FEATURES + ISO_FEATURES),
        ("full (+free)", g3,
         lag4 + cal_base + WEATHER_FEATURES + FUEL_FEATURES + ISO_FEATURES + g3),
        ("+outages", OUTAGE_FEATURES,
         lag4 + cal_base + WEATHER_FEATURES + FUEL_FEATURES + ISO_FEATURES + g3
         + OUTAGE_FEATURES),
    ]
    rows = []
    for name, _, feats in ladder:
        mdls, m = train_models(dataset, val_days=val_days, features=feats, label=name)
        rows.append((name, feats, mdls, m))

    print("\n[ablation] 90-day holdout, fresh conformal calibration per row")
    print(f"{'model':<16} {'MAE':>6} {'dMAE':>6} {'RMSE':>6} {'cover':>6} {'bias':>7}  verdict")
    dropped_groups: list[list[str]] = []
    prev_mae = None
    for (name, group, feats), (_, _, mdls, m) in zip(
        [(n, g, f) for n, g, f in ladder], rows
    ):
        d = "" if prev_mae is None else f"{prev_mae - m['mae_p50']:+.2f}"
        verdict = ""
        if group is not None:
            if prev_mae - m["mae_p50"] >= 0.05:
                verdict = "keep"
            else:
                verdict = "DROP (<0.05 MAE)"
                dropped_groups.append(group)
        print(f"{name:<16} {m['mae_p50']:>6.2f} {d:>6} {m['rmse_p50']:>6.2f} "
              f"{m['band_coverage_p10_p90']:>6.0%} {m['bias_p50']:>+7.2f}  {verdict}")
        prev_mae = m["mae_p50"]

    # Permutation importance (P50 model of the full row, validation window).
    from sklearn.inspection import permutation_importance
    full_name, full_feats, full_models, full_metrics = rows[-1]
    df = dataset.dropna(subset=full_feats + ["lmp"]).sort_index()
    cutoff = df.index.max() - pd.Timedelta(days=val_days)
    va = df[df.index > cutoff]
    imp = permutation_importance(
        full_models[0.5], va[full_feats], va["lmp"],
        n_repeats=5, random_state=0, scoring="neg_mean_absolute_error",
    )
    top = sorted(zip(full_feats, imp.importances_mean, imp.importances_std),
                 key=lambda t: -t[1])[:15]
    print("\n[ablation] permutation importance, full-model P50 (dMAE when shuffled):")
    for f, mean, std in top:
        print(f"  {f:<18} {mean:+.3f} +/- {std:.3f}")

    dropped = [f for grp in dropped_groups for f in grp]
    kept = [f for f in rows[-1][1] if f not in dropped]
    if not dropped:
        return kept, full_models, full_metrics
    # Ladder marginals are order-dependent; a group that looked flat mid-ladder
    # can still carry weight jointly (interactions). Only drop if the joint
    # removal is actually ~free.
    print(f"[ablation] drop-rule candidate(s): {dropped}; testing joint removal")
    mdls_k, m_k = train_models(dataset, val_days=val_days, features=kept, label="shipped")
    if m_k["mae_p50"] - full_metrics["mae_p50"] >= 0.05:
        print(
            f"[ablation] joint removal costs {m_k['mae_p50'] - full_metrics['mae_p50']:+.2f} MAE "
            f"({m_k['mae_p50']:.2f} vs {full_metrics['mae_p50']:.2f}) - ladder marginal "
            f"understated the group; KEEPING {dropped}"
        )
        return rows[-1][1], full_models, full_metrics
    print(f"[ablation] shipping without dropped group(s): {dropped}")
    return kept, mdls_k, m_k


# ---------------------------------------------------------------------------
# Prediction
# ---------------------------------------------------------------------------

def estimate_for_frame(bundle: dict, X: pd.DataFrame,
                       widen: float | np.ndarray | None = None,
                       shift: float | np.ndarray = 0.0) -> pd.DataFrame:
    """Quantile predictions with conformal widening.

    widen=None uses the bundle's trained widening; widen=0.0 yields the raw
    quantiles (used by the walk-forward layer, which recomputes the band from
    trailing recentered errors). shift is a location correction subtracted
    from all three quantiles BEFORE widening (trailing recentering c_k).
    """
    feats = bundle["features"]
    missing = [f for f in feats if f not in X.columns]
    if missing:
        raise RuntimeError(f"Feature columns missing at predict time: {missing}")
    Xs = X[feats]
    if widen is None:
        widen = float(bundle.get("conformal_widen", 0.0))  # 0.0 for pre-conformal bundles
    p10 = bundle["models"][0.1].predict(Xs) - shift - widen
    p50 = bundle["models"][0.5].predict(Xs) - shift
    p90 = bundle["models"][0.9].predict(Xs) - shift + widen
    out = pd.DataFrame(
        {"p10": np.minimum(p10, p50), "p50": p50, "p90": np.maximum(p90, p50)}, index=X.index
    )
    return out


# ---------------------------------------------------------------------------
# Walk-forward issue-time layer: trailing recentering + trailing conformal
# ---------------------------------------------------------------------------

RECENTER_DAYS, RECENTER_MIN = 14, 7     # scalar-fallback trailing mean of (P50 - actual)
RECENTER_H_DAYS, RECENTER_H_MIN = 28, 14  # per-hour recentering: window / min obs per hour
TRAILCONF_DAYS, TRAILCONF_MIN = 30, 14  # trailing 80th-pct conformity band
HE_ALL = pd.RangeIndex(1, 25, name="he")
# Band blocks: the conformity distribution differs sharply between the solar
# trough and the evening ramp (OOS coverage 59% at HE15 vs 80% overnight under
# the single pooled w), so w is estimated per block rather than per hour to
# keep ~7-9x more observations per estimate than a per-hour w would have.
HOUR_BLOCK = {h: ("night" if h <= 7 else "solar" if h <= 16 else
                  "ramp" if h <= 21 else "eve") for h in range(1, 25)}


def _walk_forward_cw(T: date, horizon_days: int, days: list, e_hour: dict,
                     ep_hour: dict, base_widen: float | None
                     ) -> tuple[pd.Series, pd.Series | None]:
    """Per-PT-hour (c, w) Series (index HE 1..24) for delivery day T issued at
    horizon k, strictly walk-forward: only delivery days <= T - k (scored by
    the 10:00 PT issue moment) contribute.
    c: per-hour mean error over the trailing RECENTER_H_DAYS days for hours
    with >= RECENTER_H_MIN observations; hours short of that fall back to the
    scalar RECENTER_DAYS-day mean (>= RECENTER_MIN days, else 0). The bias is
    hour-shaped (solar trough under-forecast, evening over-forecast), which a
    daily scalar cancels to ~0 by construction.
    w: per-HOUR_BLOCK 80th pct of pooled hourly E' over the trailing
    TRAILCONF_DAYS days (>= TRAILCONF_MIN days, else base_widen everywhere)."""
    cutoff = T - timedelta(days=horizon_days)
    hist = [d for d in days if d <= cutoff and d in e_hour]
    last_c = hist[-RECENTER_DAYS:]
    c0 = (float(np.mean([float(e_hour[d].mean()) for d in last_c]))
          if len(last_c) >= RECENTER_MIN else 0.0)
    c = pd.Series(c0, index=HE_ALL, dtype=float)
    last_h = hist[-RECENTER_H_DAYS:]
    if last_h:
        eh = pd.concat([e_hour[d] for d in last_h])
        g = eh.groupby(level=0).agg(["mean", "count"])
        ok = g.index[g["count"] >= RECENTER_H_MIN]
        c.loc[ok] = g.loc[ok, "mean"]
    last_w = hist[-TRAILCONF_DAYS:]
    if len(last_w) >= TRAILCONF_MIN:
        ep = pd.concat([ep_hour[d] for d in last_w])
        blk = np.array([HOUR_BLOCK[h] for h in ep.index])
        w = pd.Series(float(np.quantile(ep.to_numpy(), 0.80)), index=HE_ALL, dtype=float)
        for b in set(blk):
            hours = [h for h in HE_ALL if HOUR_BLOCK[h] == b]
            w.loc[hours] = float(np.quantile(ep.to_numpy()[blk == b], 0.80))
    elif base_widen is None:
        w = None
    else:
        w = pd.Series(float(base_widen), index=HE_ALL, dtype=float)
    return c, w


def _walk_forward_state(raw: pd.DataFrame, y: pd.Series, horizon_days: int,
                        base_widen: float | None, recenter: bool = True):
    """Chronological per-delivery-day error state for the walk-forward layer.

    For each delivery day D (with actuals) records the per-hour P50 errors and
    the hourly conformity scores E' computed with the per-hour recentering c
    that was in force when D was issued - later issues consume exactly what a
    live system would have logged."""
    la = raw.index.tz_convert(LA_TZ)
    la_day = pd.Index(la.date)
    la_he = pd.Index(la.hour + 1)
    days = sorted(set(la_day))
    zero = pd.Series(0.0, index=HE_ALL)
    e_hour: dict = {}
    ep_hour: dict = {}
    c_by_day: dict = {}
    w_by_day: dict = {}
    for T in days:
        c, w = _walk_forward_cw(T, horizon_days, days, e_hour, ep_hour, base_widen)
        if not recenter:
            c = zero
        m = la_day == T
        he = la_he[m]
        p10 = raw.loc[m, "p10"].to_numpy()
        p50 = raw.loc[m, "p50"].to_numpy()
        p90 = raw.loc[m, "p90"].to_numpy()
        yy = y.loc[m].to_numpy()
        cr = c.reindex(he).to_numpy()
        c_by_day[T], w_by_day[T] = c, w
        e_hour[T] = pd.Series(p50 - yy, index=he)
        ep_hour[T] = pd.Series(np.maximum((p10 - cr) - yy, yy - (p90 - cr)), index=he)
    return days, e_hour, ep_hour, c_by_day, w_by_day


def apply_walk_forward(raw: pd.DataFrame, y: pd.Series, horizon_days: int,
                       base_widen: float, recenter: bool = True) -> pd.DataFrame:
    """Recentred + trailing-conformal quantiles for a historical frame.
    raw must be UNwidened quantiles (estimate_for_frame(..., widen=0.0)).
    recenter=False keeps P50 untouched (naive engine: band only)."""
    days, e_hour, ep_hour, c_by, w_by = _walk_forward_state(
        raw, y, horizon_days, base_widen, recenter=recenter)
    la = raw.index.tz_convert(LA_TZ)
    la_day = pd.Index(la.date)
    la_he = pd.Index(la.hour + 1)
    c = np.array([float(c_by[d][h]) for d, h in zip(la_day, la_he)])
    w = np.array([float(w_by[d][h]) for d, h in zip(la_day, la_he)])
    p50 = raw["p50"].to_numpy() - c
    p10 = raw["p10"].to_numpy() - c - w
    p90 = raw["p90"].to_numpy() - c + w
    return pd.DataFrame({"p10": np.minimum(p10, p50), "p50": p50,
                         "p90": np.maximum(p90, p50), "c": c, "w": w}, index=raw.index)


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


def _refresh_source(label: str, cache_name: str, fetcher, node_args, start, end, data_dir):
    """Incremental refresh with stale-cache fallback; requires an existing cache."""
    if _load_cache(data_dir / f"{cache_name}.csv") is None:
        raise SystemExit(f"No {cache_name} cache for {label} features. Run `fetch` first.")
    try:
        return fetcher(*node_args, start, end, data_dir)
    except Exception as e:  # noqa: BLE001 - stale cache may still cover the lags
        print(f"[predict] WARNING: {label} refresh failed ({e}); using cached data")
        return _load_cache(data_dir / f"{cache_name}.csv")


def predict_date(bundles: dict, target: date, out_dir: Path, data_dir: Path) -> pd.DataFrame:
    today_la = pd.Timestamp.now(tz=LA_TZ).date()
    days_ahead = (target - today_la).days
    if days_ahead > 15:
        raise SystemExit(f"{target} is beyond the ~16 day weather forecast horizon.")
    forecast_days = int(np.clip(days_ahead + 2, 3, 16))

    near, far = bundles.get("near"), bundles.get("far")
    node = (near or far)["node"]

    # Sources published before the 10:00 PT D-1 bid. The refresh window ends one
    # day past the last publishable delivery day (prices for D+1 publish ~13:00
    # today, so today+2 is the horizon); the extra day covers the PT hours of
    # D-1 whose UTC stamps land on day D. OASIS omits unpublished intervals.
    refresh_start = today_la - timedelta(days=14)
    refresh_end = min(target, today_la + timedelta(days=2)) + timedelta(days=1)
    bid_boundary = pd.Timestamp(f"{target}", tz=LA_TZ)
    needs_lmp = any(
        b is not None and any(f in b["features"] for f in LAG_FEATURES + ISSUE_PRICE_FEATURES)
        for b in (near, far)
    )
    lmp = None
    if needs_lmp:  # legacy weather-only bundles skip the price machinery
        print("[predict] refreshing DAM LMP cache for price-lag features")
        lmp = _refresh_source("lag", f"lmp_{node}", fetch_dam_lmp, (node,),
                              refresh_start, refresh_end, data_dir)
        # Bid-time truncation: the cache may hold prices on/after the target day
        # (published 13:00 PT on D-1, after the 10:00 bid) - drop them before
        # building features, then let the tripwire prove it.
        lmp = lmp[lmp.index < bid_boundary]
        assert_day_ahead_safe(target, lmp=lmp)

    print(f"[predict] fetching weather forecast ({forecast_days} days ahead, 2 days back)")
    wx = fetch_weather_forecast(forecast_days=forecast_days, past_days=2)
    # Persist the live frame: these snapshots are the ground truth for
    # validating the training seam (which run does the API serve at this
    # hour, and were seam-boundary hours truly available at issue?).
    snap_dir = data_dir / "wx_snapshots"
    snap_dir.mkdir(parents=True, exist_ok=True)
    snap_path = snap_dir / f"wx_{pd.Timestamp.now(tz='UTC'):%Y%m%dT%H%M}Z_{target}.csv"
    _save_cache(wx, snap_path)
    print(f"[predict] weather snapshot -> {snap_path}")

    # Declared-vintage check: a bundle trained on seam frames must be served
    # by the live forecast API (always vintage-legal); an era5-trained bundle
    # gets a loud warning - it was certified on hindsight inputs.
    if any(b is not None and b.get("weather_source") != "fcst" for b in (near, far)):
        print("[predict] WARNING: bundle trained on ERA5 hindsight weather; "
              "live skill will be below its validation metrics")

    # Try the full-featured near bundle for D+1 only: the backtest certifies
    # k=2 on the far bundle under the morning-of-issue convention, and an
    # afternoon k=2 run must not silently ship a different (uncertified)
    # near-bundle forecast recentered with k=1 error statistics.
    chosen, sel = None, None
    if near is not None and days_ahead <= 1:
        gas = ghg = load_fc = ren_fc = None
        if any(f in near["features"] for f in FUEL_FEATURES):
            gas = _refresh_source("fuel", "gas_socal_citygate", fetch_gas_prices, (),
                                  refresh_start, refresh_end, data_dir)
            ghg = _refresh_source("fuel", "ghg_allowance", fetch_ghg_prices, (),
                                  refresh_start, refresh_end, data_dir)
            gas = gas[gas.index < bid_boundary]
            ghg = ghg[ghg.index < bid_boundary]
            assert_day_ahead_safe(target, gas=gas, ghg=ghg)
        if any(f in near["features"] for f in ISO_FEATURES):
            iso_end = target + timedelta(days=2)  # forecasts extend past today
            load_fc = _refresh_source("ISO", "load_fc_2da", fetch_load_forecast, (),
                                      refresh_start, iso_end, data_dir)
            ren_fc = _refresh_source("ISO", "ren_fc_dam_SP15", fetch_ren_forecast, (),
                                     refresh_start, iso_end, data_dir)
        outages = None
        if any(f in near["features"] for f in OUTAGE_FEATURES):
            outages = _refresh_source("outage", "outages_daily", fetch_outages, (),
                                      refresh_start, min(target, today_la + timedelta(days=1)),
                                      data_dir)

        X = build_features(wx)
        if any(f in near["features"] for f in LAG_FEATURES):
            X = X.join(build_lag_features(lmp, X.index))
        if gas is not None:
            X = X.join(build_fuel_features(gas["gas"], ghg["ghg"], X.index))
        if load_fc is not None:
            X = X.join(build_iso_features(load_fc["load_fc"], ren_fc["solar_fc"],
                                          ren_fc["wind_fc"], X.index))
        if outages is not None:
            X = X.join(build_outage_features(outages, X.index, horizon_days=1))
        la_dates = np.array(X.index.tz_convert(LA_TZ).date)
        sel_near = X[la_dates == target]
        if sel_near.empty:
            raise SystemExit(f"No forecast hours found for {target}. Try a nearer date.")
        na = sel_near[near["features"]].isna()
        if na.to_numpy().any():
            missing = sorted(na.any(axis=0)[na.any(axis=0)].index.tolist())
            if far is None:
                raise SystemExit(
                    f"Features incomplete for {target} ({missing}) and no far-horizon "
                    f"bundle available. Retrain, or try again after the sources publish."
                )
            print(f"[predict] near-bundle features unpublished for {target}: {missing}; "
                  f"falling back to the far-horizon bundle")
        else:
            chosen, sel = near, sel_near

    if chosen is None:
        if far is None:
            raise SystemExit("No far-horizon bundle saved. Run `train` first.")
        # Issue-relative features: anchor at today (the last published delivery
        # day), truncate the price series there, and let the tripwire prove it.
        issue = today_la
        k = max(days_ahead, 1)
        lmp_issue = lmp[lmp.index < pd.Timestamp(f"{issue + timedelta(days=1)}", tz=LA_TZ)]
        assert_day_ahead_safe(target, issue=issue, lmp=lmp_issue)
        Xf = build_features(wx)
        Xf = Xf.join(build_issue_lag_features(lmp_issue, Xf.index, horizon_days=k))
        if any(f in far["features"] for f in OUTAGE_FEATURES):
            out_far = _refresh_source("outage", "outages_daily", fetch_outages, (),
                                      refresh_start, today_la + timedelta(days=1), data_dir)
            Xf = Xf.join(build_outage_features(out_far, Xf.index, horizon_days=k))
        la_dates = np.array(Xf.index.tz_convert(LA_TZ).date)
        sel_far = Xf[la_dates == target]
        if sel_far.empty:
            raise SystemExit(f"No forecast hours found for {target}. Try a nearer date.")
        if not (min(FAR_TRAIN_HORIZONS) <= k <= max(FAR_TRAIN_HORIZONS)):
            print(f"[predict] NOTE: horizon k={k} outside trained range "
                  f"{min(FAR_TRAIN_HORIZONS)}-{max(FAR_TRAIN_HORIZONS)}; "
                  f"the model extrapolates flat in horizon_days")
        na = sel_far[far["features"]].isna()
        if na.to_numpy().any():
            missing = sorted(na.any(axis=0)[na.any(axis=0)].index.tolist())
            raise SystemExit(
                f"Far-horizon features incomplete for {target}: {missing}. lag_recent "
                f"needs the issue day's prices and the regime windows need the trailing "
                f"30 days; rebuild history with `fetch` if the cache has holes."
            )
        chosen, sel = far, sel_far

    kind = "near" if chosen is near else "far"
    print(f"[predict] using {kind} bundle ({len(chosen['features'])} features)")

    # Walk-forward issue-time layer: trailing recentering + trailing conformal,
    # computed by scoring the bundle's own simulated issues over the trailing
    # weeks from caches (strictly <= issue-day actuals; same rules as backtest).
    # The prevrun cache must be refreshed here — only `fetch` otherwise extends
    # it, and a frozen cache silently freezes c/w weeks in the past.
    k_eff = max(days_ahead, 1)
    c_t, w_t = None, None
    if _load_cache(data_dir / "weather_prevrun.csv") is not None:
        _refresh_source("prevrun weather", "weather_prevrun", fetch_weather_prevrun,
                        (), today_la - timedelta(days=70), today_la, data_dir)
    hist = _trailing_issue_rows(chosen, k_eff, data_dir, node, lmp)
    if hist is not None and len(hist):
        raw_h = estimate_for_frame(chosen, hist, widen=0.0)
        st_days, st_e, st_ep, _, _ = _walk_forward_state(raw_h, hist["lmp"], k_eff, None)
        c_t, w_t = _walk_forward_cw(target, k_eff, st_days, st_e, st_ep, None)
        last_scored = max(st_days) if st_days else None
        if last_scored is not None and (target - last_scored).days > k_eff + 3:
            print(f"[predict] WARNING: walk-forward layer STALE — last scored "
                  f"delivery day is {last_scored} for target {target}; shipping "
                  f"c=0 and the bundle band instead of a weeks-old correction")
            c_t, w_t = None, None
    c_msg = "0" if c_t is None else f"mean {c_t.mean():+.2f} [{c_t.min():+.2f}..{c_t.max():+.2f}]"
    w_msg = "bundle" if w_t is None else f"mean {w_t.mean():.2f} [{w_t.min():.2f}..{w_t.max():.2f}]"
    print(f"[predict] walk-forward layer at k={k_eff}: per-hour shift c={c_msg}, "
          f"per-block band w={w_msg} "
          f"({len(hist) // 24 if hist is not None else 0} trailing scored days)")
    he_sel = pd.Index(sel.index.tz_convert(LA_TZ).hour + 1)
    shift = 0.0 if c_t is None else c_t.reindex(he_sel).to_numpy()
    widen = None if w_t is None else w_t.reindex(he_sel).to_numpy()
    est = estimate_for_frame(chosen, sel, widen=widen, shift=shift)
    gen = (f"{chosen.get('weather_source', 'era5')}"
           f"@{str(chosen.get('trained_at', 'unknown'))[:10]}+wf")
    return _emit_forecast(est, node, target, out_dir, gen)


def _trailing_issue_rows(bundle: dict, k: int, data_dir: Path, node: str,
                         lmp: pd.DataFrame, days_back: int = 60) -> pd.DataFrame | None:
    """Feature rows + actuals for the bundle's horizon-k issues over the
    trailing weeks, built from caches (seam weather). Returns None when the
    prevrun cache is absent (era5-legacy setups skip the layer)."""
    wxp = _load_cache(data_dir / "weather_prevrun.csv")
    if wxp is None or lmp is None:
        return None
    start = pd.Timestamp.now(tz="UTC") - pd.Timedelta(days=days_back)
    wx = select_issue_vintage(wxp[wxp.index >= start - pd.Timedelta(days=2)], min(k, 7))
    X = build_features(wx)
    if any(f in bundle["features"] for f in LAG_FEATURES):
        X = X.join(build_lag_features(lmp, X.index))
    if any(f in bundle["features"] for f in ISSUE_PRICE_FEATURES):
        X = X.join(build_issue_lag_features(lmp, X.index, horizon_days=k))
    if any(f in bundle["features"] for f in FUEL_FEATURES):
        gas = _load_cache(data_dir / "gas_socal_citygate.csv")
        ghg = _load_cache(data_dir / "ghg_allowance.csv")
        if gas is None or ghg is None:
            return None
        X = X.join(build_fuel_features(gas["gas"], ghg["ghg"], X.index))
    if any(f in bundle["features"] for f in ISO_FEATURES):
        load_fc = _load_cache(data_dir / "load_fc_2da.csv")
        ren_fc = _load_cache(data_dir / "ren_fc_dam_SP15.csv")
        if load_fc is None or ren_fc is None:
            return None
        X = X.join(build_iso_features(load_fc["load_fc"], ren_fc["solar_fc"],
                                      ren_fc["wind_fc"], X.index))
    if any(f in bundle["features"] for f in OUTAGE_FEATURES):
        outages = _load_cache(data_dir / "outages_daily.csv")
        if outages is None:
            return None
        X = X.join(build_outage_features(outages, X.index, horizon_days=k))
    return X.join(lmp["lmp"], how="inner").dropna(subset=bundle["features"] + ["lmp"])


def predict_naive(target: date, out_dir: Path, data_dir: Path, node: str) -> pd.DataFrame:
    """Naive engine: P50 = naive_weekly (same PT hour, delivery day T-7,
    issue-legal at every k <= 7) with a conformal band from trailing naive
    errors under the same walk-forward discipline as the model layer."""
    today_la = pd.Timestamp.now(tz=LA_TZ).date()
    k = max((target - today_la).days, 1)
    if k > 7:
        raise SystemExit(f"naive engine reaches D+7 (needs T-7 published); k={k}")
    lmp = _refresh_source("lag", f"lmp_{node}", fetch_dam_lmp, (node,),
                          today_la - timedelta(days=14),
                          min(target, today_la + timedelta(days=2)) + timedelta(days=1), data_dir)
    bid_boundary = pd.Timestamp(f"{target}", tz=LA_TZ)
    lmp = lmp[lmp.index < bid_boundary]
    assert_day_ahead_safe(target, issue=today_la, lmp=lmp[lmp.index < pd.Timestamp(
        f"{today_la + timedelta(days=1)}", tz=LA_TZ)])

    idx_t = pd.date_range(pd.Timestamp(f"{target}", tz=LA_TZ),
                          pd.Timestamp(f"{target + timedelta(days=1)}", tz=LA_TZ)
                          - pd.Timedelta(hours=1), freq="h").tz_convert("UTC")
    nw_t = build_issue_lag_features(lmp, idx_t, horizon_days=7)["lag_recent"]
    if nw_t.isna().any():
        raise SystemExit(f"naive engine: T-7 prices incomplete for {target}")

    hist_idx = lmp.index[lmp.index >= lmp.index.max() - pd.Timedelta(days=60)]
    nh = build_issue_lag_features(lmp, hist_idx, horizon_days=7)["lag_recent"]
    hist_ok = ~nh.isna()
    n_raw = pd.DataFrame({"p10": nh[hist_ok], "p50": nh[hist_ok], "p90": nh[hist_ok]})
    y_h = lmp["lmp"].reindex(n_raw.index)
    st_days, st_e, st_ep, _, _ = _walk_forward_state(n_raw, y_h, k, None, recenter=False)
    _, w = _walk_forward_cw(target, k, st_days, st_e, st_ep, None)
    if w is None:
        raise SystemExit("naive engine: fewer than 14 trailing scored days for the band")
    print(f"[predict] naive engine at k={k}: per-block band w mean {w.mean():.2f} "
          f"[{w.min():.2f}..{w.max():.2f}] ({len(st_days)} trailing scored days)")
    w_arr = w.reindex(pd.Index(idx_t.tz_convert(LA_TZ).hour + 1)).to_numpy()
    est = pd.DataFrame({"p10": nw_t - w_arr, "p50": nw_t, "p90": nw_t + w_arr}, index=idx_t)
    return _emit_forecast(est, node, target, out_dir, f"naive-weekly@{today_la}")


def _emit_forecast(est: pd.DataFrame, node: str, target: date, out_dir: Path,
                   model_gen: str) -> pd.DataFrame:
    pt = est.index.tz_convert(LA_TZ)
    # Raw arrays, not Series: a Series would be realigned against the string
    # index (pandas parses the labels back to timestamps), scrambling rows.
    table = pd.DataFrame(
        {
            "he_pt": np.asarray(pt.hour + 1),
            "p10": est["p10"].round(2).to_numpy(),
            "p50": est["p50"].round(2).to_numpy(),
            "p90": est["p90"].round(2).to_numpy(),
        },
        index=pt.strftime("%Y-%m-%d %H:%M"),
    )
    table.index.name = "interval_start_pt"

    print(f"\nCAISO DAM {node} estimate for {target} ($/MWh) [{model_gen}]\n")
    print(table.to_string())
    onpeak = table["p50"][(table["he_pt"] >= 7) & (table["he_pt"] <= 22)]
    print(f"\nDaily avg P50 {table['p50'].mean():.2f} | on-peak (HE7-22) P50 {onpeak.mean():.2f}")

    out_dir.mkdir(parents=True, exist_ok=True)
    # Issue provenance: evaluate uses these to keep scorecard.csv live-issued
    # only (re-issues under newer models go to the comparison table instead).
    table["issued_at_utc"] = pd.Timestamp.now(tz="UTC").isoformat()
    table["model_gen"] = model_gen
    stem = f"dam_{node}_{target}"
    csv_path = out_dir / f"{stem}.csv"
    # A forecast issued before the 10:00 PT D-1 bid deadline is the scorecard's
    # evidence and must never be overwritten by a later re-run.
    deadline = pd.Timestamp(f"{target - timedelta(days=1)} 10:00", tz=LA_TZ)
    if csv_path.exists():
        try:
            prev_issued = pd.Timestamp(pd.read_csv(csv_path)["issued_at_utc"].iloc[0])
        except Exception:  # noqa: BLE001 - unreadable/legacy file: keep it too
            prev_issued = None
        if prev_issued is None or prev_issued <= deadline:
            stem = f"{stem}.reissue-{pd.Timestamp.now(tz='UTC'):%Y%m%dT%H%M}Z"
            csv_path = out_dir / f"{stem}.csv"
            print(f"[predict] existing forecast for {target} was issued "
                  f"pre-deadline; preserving it, writing this run to {csv_path}")
    table.to_csv(csv_path)

    png_path = out_dir / f"{stem}.png"
    _plot_curve(table, node, target, png_path)
    print(f"[predict] saved {csv_path} and {png_path}")
    return table


def _plot_curve(table: pd.DataFrame, node: str, target: date, path: Path,
                actual: np.ndarray | None = None) -> None:
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    x = table["he_pt"].to_numpy()
    fig, ax = plt.subplots(figsize=(9, 4.5))
    ax.fill_between(x, table["p10"], table["p90"], alpha=0.25, label="P10-P90")
    ax.plot(x, table["p50"], marker="o", lw=2, label="P50")
    if actual is not None:
        ax.plot(x, actual, marker="x", lw=1.5, ls="--", color="black", label="actual")
    ax.set_xlabel("Hour ending (Pacific)")
    ax.set_ylabel("$/MWh")
    ax.set_title(f"CAISO DAM {node} - {target} (weather-driven estimate)")
    ax.set_xticks(range(1, len(x) + 1, 2))
    ax.grid(alpha=0.3)
    ax.legend()
    fig.tight_layout()
    fig.savefig(path, dpi=150)
    plt.close(fig)


# ---------------------------------------------------------------------------
# Self test on synthetic data (no network required)
# ---------------------------------------------------------------------------

def selftest() -> None:
    print("[selftest] generating synthetic weather and prices (no network)")
    rng = np.random.default_rng(0)
    idx = pd.date_range("2024-01-01", periods=24 * 420, freq="h", tz="UTC")
    n = len(idx)
    la_hour = idx.tz_convert(LA_TZ).hour.to_numpy()
    doy = idx.dayofyear.to_numpy()

    def temp_series(base: float) -> np.ndarray:
        seasonal = 9.0 * np.sin(2 * np.pi * (doy - 100) / 365.25)
        diurnal = 6.0 * np.sin(2 * np.pi * (la_hour - 9) / 24.0)
        return base + seasonal + diurnal + rng.normal(0, 1.5, n)

    sun = np.maximum(0.0, np.sin(np.pi * (la_hour - 6) / 12.0))
    data = {}
    for name, _, _, _ in LOAD_CITIES:
        data[f"temperature_2m__{name}"] = temp_series(17.0 + rng.normal(0, 1))
        data[f"relative_humidity_2m__{name}"] = np.clip(55 + rng.normal(0, 8, n), 5, 100)
        data[f"shortwave_radiation__{name}"] = 750 * sun * (1 - 0.3 * rng.random(n))
        data[f"wind_speed_10m__{name}"] = np.abs(rng.normal(4, 2, n))
        data[f"cloud_cover__{name}"] = np.clip(rng.normal(30, 20, n), 0, 100)
    for name, _, _ in WIND_SITES + SOLAR_SITES:
        data[f"temperature_2m__{name}"] = temp_series(18.0)
        data[f"relative_humidity_2m__{name}"] = np.clip(45 + rng.normal(0, 8, n), 5, 100)
        data[f"shortwave_radiation__{name}"] = 850 * sun * (1 - 0.2 * rng.random(n))
        data[f"wind_speed_10m__{name}"] = np.abs(rng.normal(6, 3, n))
        data[f"cloud_cover__{name}"] = np.clip(rng.normal(20, 15, n), 0, 100)
    wx = pd.DataFrame(data, index=idx)

    X = build_features(wx)

    # Synthetic fuel/carbon: gas as a positive random walk, GHG as a slow drift
    # published only every few days (exercises the forward-fill).
    gas = pd.Series(np.abs(4.0 + np.cumsum(rng.normal(0, 0.05, n))), index=idx, name="gas")
    ghg_daily_idx = idx[:: 24 * 3]
    ghg = pd.Series(30.0 + 0.01 * np.arange(len(ghg_daily_idx)), index=ghg_daily_idx, name="ghg")
    fuel = build_fuel_features(gas, ghg, idx)
    X = X.join(fuel)

    # Synthetic ISO day-ahead quantities, correlated with the weather drivers.
    load_fc = pd.Series(25000 + 900 * X["cdd"] + 300 * X["hdd"] + rng.normal(0, 300, n), index=idx)
    solar_fc = pd.Series(9.0 * X["rad_solar"] + rng.normal(0, 150, n), index=idx).clip(lower=0)
    wind_fc = pd.Series(2500 * X["wind_pw"] + rng.normal(0, 100, n), index=idx).clip(lower=0)
    X = X.join(build_iso_features(load_fc, solar_fc, wind_fc, idx))

    # Synthetic daily outage report: seasonal planned + spiky forced component,
    # with a few missing report days to exercise the as-of fallback.
    n_days = n // 24
    day_idx = pd.date_range(idx[0].normalize(), periods=n_days, freq="D", tz="UTC")
    planned = 3000 + 1500 * np.sin(2 * np.pi * np.arange(n_days) / 365.0)
    forced = np.abs(2000 + np.cumsum(rng.normal(0, 120, n_days)))
    outages_synth = pd.DataFrame(
        {"outage_mw": planned + forced, "outage_forced_mw": forced}, index=day_idx)
    outages_synth = outages_synth.drop(outages_synth.index[100:103])  # missing days
    X = X.join(build_outage_features(outages_synth, idx, horizon_days=1))

    evening = ((X["hour"] >= 18) & (X["hour"] <= 21)).astype(float)
    y = (
        32.0
        + 3.0 * X["cdd"]
        + 1.0 * X["hdd"]
        - 0.035 * X["rad_solar"]
        - 8.0 * X["wind_pw"]
        + 12.0 * evening
        + 2.0 * (X["gas_lag1"] - 4.0)
        + rng.normal(0, 6, n)
        + np.where(rng.random(n) < 0.01, rng.exponential(40, n), 0.0)
    )
    y = pd.Series(y, index=idx, name="lmp")
    # Synthetic congestion component: episodic, mostly small and negative.
    mcc = pd.Series(np.where(rng.random(n) < 0.3, rng.normal(-3, 4, n), 0.0), index=idx)
    lmp_frame = pd.DataFrame({"lmp": y, "mcc": mcc})
    X = X.join(build_lag_features(lmp_frame, idx))
    dataset = X.copy()
    dataset["lmp"] = y

    # Leakage tripwire must fire on data crossing the target-day boundary.
    probe_day = idx[-24].tz_convert(LA_TZ).date()
    try:
        assert_day_ahead_safe(probe_day, lmp=lmp_frame)
        raise SystemExit("selftest FAIL: leakage guard did not fire")
    except AssertionError:
        pass
    assert_day_ahead_safe(probe_day, lmp=lmp_frame[lmp_frame.index < pd.Timestamp(f"{probe_day}", tz=LA_TZ)])

    models, metrics = train_models(dataset, val_days=45)
    assert metrics["mae_p50"] < 10.0, f"selftest MAE too high: {metrics['mae_p50']:.2f}"
    assert 0.55 <= metrics["band_coverage_p10_p90"] <= 0.99, "selftest band coverage off"

    # Far-horizon bundle machinery must run end to end: horizon-sampled
    # issue-relative price features joined with per-horizon seam weather.
    # Synthetic previous-runs cache: lead-N values = truth + noise growing in N.
    prev_cols = {}
    for c in wx.columns:
        v, site = c.split("__")
        for lead in range(1, 8):
            prev_cols[f"{v}_previous_day{lead}__{site}"] = (
                wx[c].to_numpy() + rng.normal(0, 0.3 * lead, n)
            )
    wx_prev = pd.DataFrame(prev_cols, index=idx)

    # Vintage tripwire: illegal horizons and missing leads must raise.
    for bad_k in (0, 8):
        try:
            select_issue_vintage(wx_prev, bad_k)
            raise SystemExit(f"selftest FAIL: vintage guard passed k={bad_k}")
        except AssertionError:
            pass
    try:
        select_issue_vintage(wx_prev.drop(columns=[f"temperature_2m_previous_day3__{LOAD_CITIES[0][0]}"]),
                             3)
        raise SystemExit("selftest FAIL: vintage guard passed missing lead column")
    except AssertionError:
        pass
    seam3 = select_issue_vintage(wx_prev, 3)
    assert list(seam3.columns) == list(wx.columns), "seam frame schema mismatch"

    # Walk-forward layer: recentering must remove a constant bias, and the
    # truncation proof must hold (no future dependence in c or w).
    wf_idx = pd.date_range("2025-01-01", periods=24 * 60, freq="h", tz="UTC")
    truth = pd.Series(30 + rng.normal(0, 3, len(wf_idx)), index=wf_idx)
    biased = pd.DataFrame({"p10": truth - 5 + 4.0, "p50": truth + 4.0,
                           "p90": truth + 5 + 4.0}, index=wf_idx)
    adj = apply_walk_forward(biased, truth, 2, base_widen=1.0)
    wf_days = pd.Index(wf_idx.tz_convert(LA_TZ).date)
    tail = wf_days >= wf_idx[24 * 30].tz_convert(LA_TZ).date()
    resid = (adj["p50"] - truth)[tail]
    assert abs(resid.mean()) < 0.5, f"recentering failed to remove bias: {resid.mean():.2f}"
    T_wf = wf_idx[24 * 45].tz_convert(LA_TZ).date()
    keep = wf_days <= T_wf - timedelta(days=2)
    st = _walk_forward_state(biased[keep], truth[keep], 2, 1.0)
    c_t, w_t = _walk_forward_cw(T_wf, 2, st[0], st[1], st[2], 1.0)
    dm = wf_days == T_wf
    he_dm = pd.Index(wf_idx.tz_convert(LA_TZ).hour + 1)[dm]
    assert (np.allclose(c_t.reindex(he_dm).to_numpy(), adj.loc[dm, "c"].to_numpy())
            and np.allclose(w_t.reindex(he_dm).to_numpy(), adj.loc[dm, "w"].to_numpy())), \
        "walk-forward truncation proof failed"

    far_wx_by_k = {k: select_issue_vintage(wx_prev, k) for k in FAR_TRAIN_HORIZONS}
    dataset_far = build_far_dataset(far_wx_by_k, lmp_frame, outages_synth)
    _, metrics_far = train_models(dataset_far, val_days=45, features=FAR_FEATURES, label="far")
    assert metrics_far["mae_p50"] < 12.0, f"selftest far MAE too high: {metrics_far['mae_p50']:.2f}"

    # Horizon-aware guard: data through the issue day passes, anything later fires.
    issue = probe_day - timedelta(days=3)
    ok_frame = lmp_frame[lmp_frame.index < pd.Timestamp(f"{issue + timedelta(days=1)}", tz=LA_TZ)]
    assert_day_ahead_safe(probe_day, issue=issue, lmp=ok_frame)
    try:
        assert_day_ahead_safe(probe_day, issue=issue, lmp=lmp_frame)
        raise SystemExit("selftest FAIL: horizon-aware leakage guard did not fire")
    except AssertionError:
        pass

    bundle = {
        "models": models,
        "features": FEATURES,
        "node": "SELFTEST",
        "conformal_widen": metrics["conformal_widen"],
    }
    target = idx[-30].tz_convert(LA_TZ).date()
    la_dates = np.array(X.index.tz_convert(LA_TZ).date)
    sel = X[la_dates == target]
    est = estimate_for_frame(bundle, sel)
    assert len(est) >= 23, f"expected ~24 hourly rows, got {len(est)}"
    print(f"[selftest] produced {len(est)} hourly estimates for {target}")
    print("[selftest] OK - environment and pipeline logic look good")


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def cmd_fetch(args) -> None:
    data_dir = Path(args.data_dir)
    start = date.fromisoformat(args.start)
    today = pd.Timestamp.now(tz="UTC").date()
    lmp_end = date.fromisoformat(args.end) if args.end else today
    wx_end = min(lmp_end, today - timedelta(days=ARCHIVE_LAG_DAYS))

    lmp_cache = data_dir / f"lmp_{args.node}.csv"
    old = _load_cache(lmp_cache)
    if old is not None and "mcc" not in old.columns:
        print("[fetch] LMP cache predates the congestion (MCC) column; rebuilding full history")
        lmp_cache.rename(lmp_cache.with_suffix(".csv.pre-mcc.bak"))

    fetch_dam_lmp(args.node, start, lmp_end, data_dir)
    fetch_gas_prices(start, lmp_end, data_dir)
    fetch_ghg_prices(start, lmp_end, data_dir)
    fetch_load_forecast(start, lmp_end, data_dir)
    fetch_ren_forecast(start, lmp_end, data_dir)
    fetch_weather_history(start, wx_end, data_dir)
    # Forecast-vintage caches: each source has its own realtime lag.
    fetch_weather_histfcst(start, min(lmp_end, today - timedelta(days=HISTFCST_LAG_DAYS)), data_dir)
    fetch_weather_prevrun(max(start, PREVRUN_START), lmp_end, data_dir)
    fetch_outages(start, lmp_end, data_dir)
    print("[fetch] done")


def _load_training_weather(data_dir: Path, source: str):
    """Returns (near_wx, far_wx_by_k). Forecast-vintage default: the near frame
    is the lead-1/2 seam over the prevrun era plus the (recency-weightless but
    schema-complete) histfcst splice for 2023 rows; far frames are per-horizon
    seams. era5 preserves the legacy hindsight path for all horizons."""
    if source == "era5":
        wx = _load_cache(data_dir / "weather_history.csv")
        if wx is None:
            raise SystemExit("Missing weather_history.csv. Run `fetch` first.")
        return wx, {k: wx for k in FAR_TRAIN_HORIZONS}
    wxp = _load_cache(data_dir / "weather_prevrun.csv")
    wxh = _load_cache(data_dir / "weather_histfcst.csv")
    if wxp is None or wxh is None:
        raise SystemExit("Missing forecast-vintage weather caches "
                         "(weather_prevrun.csv / weather_histfcst.csv). Run `fetch` first.")
    seam1 = select_issue_vintage(wxp, 1)
    splice = wxh[wxh.index < seam1.index.min()]
    near_wx = pd.concat([splice, seam1]).sort_index()
    far_by_k = {k: select_issue_vintage(wxp, k) for k in FAR_TRAIN_HORIZONS}
    return near_wx, far_by_k


def cmd_train(args) -> None:
    data_dir, model_dir = Path(args.data_dir), Path(args.model_dir)
    lmp = _load_cache(data_dir / f"lmp_{args.node}.csv")
    if lmp is None:
        raise SystemExit("Missing cached data. Run `fetch` first.")
    wx, far_wx_by_k = _load_training_weather(data_dir, args.weather_source)
    print(f"[train] weather source: {args.weather_source} "
          f"({len(wx):,} near rows, far horizons {list(FAR_TRAIN_HORIZONS)})")

    # Secular-vs-seasonal diagnostic: same season, one year apart.
    s = lmp["lmp"]
    pt = s.index.tz_convert(LA_TZ)
    for yr in (2025, 2026):
        seg = s[(pt.year == yr) & (pt.month >= 4) & (pt.month <= 6)]
        if len(seg):
            print(
                f"[diag] Apr-Jun {yr}: mean {seg.mean():.2f} $/MWh, "
                f"negative-hour share {(seg < 0).mean():.1%}, n={len(seg):,}"
            )

    gas = _load_cache(data_dir / "gas_socal_citygate.csv")
    ghg = _load_cache(data_dir / "ghg_allowance.csv")
    load_fc = _load_cache(data_dir / "load_fc_2da.csv")
    ren_fc = _load_cache(data_dir / "ren_fc_dam_SP15.csv")
    if gas is None or ghg is None or load_fc is None or ren_fc is None:
        raise SystemExit("Missing gas/GHG/ISO-forecast caches. Run `fetch` first.")

    outages = _load_cache(data_dir / "outages_daily.csv")
    if outages is None:
        raise SystemExit("Missing outages_daily.csv. Run `fetch` first.")

    X = build_features(wx)
    X = X.join(build_lag_features(lmp, X.index))
    X = X.join(build_fuel_features(gas["gas"], ghg["ghg"], X.index))
    X = X.join(build_iso_features(load_fc["load_fc"], ren_fc["solar_fc"], ren_fc["wind_fc"], X.index))
    X = X.join(build_outage_features(outages, X.index, horizon_days=1))
    dataset = X.join(lmp["lmp"], how="inner")

    near_features = FEATURES
    models = metrics = None
    if getattr(args, "ablation", False):
        near_features, models, metrics = run_ablation(dataset, args.val_days)
    if models is None:
        models, metrics = train_models(dataset, val_days=args.val_days, features=near_features)

    # Far-horizon bundle: weather + calendar + issue-relative price features.
    # Each historical day is sampled at every horizon in FAR_TRAIN_HORIZONS
    # with the correctly shifted price features AND (in fcst mode) the seam
    # weather vintage for that horizon, so one model learns how the
    # issue-to-target gap degrades both anchors.
    dataset_far = build_far_dataset(far_wx_by_k, lmp, outages)
    models_far, metrics_far = train_models(
        dataset_far, val_days=args.val_days, features=FAR_FEATURES, label="far"
    )

    model_dir.mkdir(parents=True, exist_ok=True)
    common = {
        "node": args.node,
        "trained_at": str(pd.Timestamp.now(tz="UTC")),
        "weather_source": args.weather_source,
    }
    era5 = args.weather_source == "era5"
    for suffix, mdls, feats, mets, lead in (
        ("", models, near_features, metrics, "era5" if era5 else "issue_seam_k1"),
        ("_far", models_far, FAR_FEATURES, metrics_far, "era5" if era5 else "issue_seam_k"),
    ):
        bundle = {
            **common,
            "models": mdls,
            "features": feats,
            "metrics": mets,
            "conformal_widen": mets["conformal_widen"],
            "train_end": str(pd.Timestamp(mets["train_cutoff"]).date()),
            "weather_lead": lead,
        }
        path = model_dir / f"dam_{args.node}{suffix}.joblib"
        joblib.dump(bundle, path)
        print(f"[train] saved model bundle -> {path}")


def cmd_evaluate(args) -> None:
    """Score a saved forecast CSV against published DAM actuals for one delivery date."""
    data_dir, out_dir = Path(args.data_dir), Path(args.out_dir)
    node = args.node
    if args.date:
        target = date.fromisoformat(args.date)
    else:
        target = (pd.Timestamp.now(tz=LA_TZ) + pd.Timedelta(days=1)).date()

    fc_path = out_dir / f"dam_{node}_{target}.csv"
    if not fc_path.exists():
        raise SystemExit(f"No saved forecast at {fc_path}. Run `predict --date {target}` first.")
    fc = pd.read_csv(fc_path)

    # Live-at-issue rule: the DAM bid deadline for delivery day T is 10:00 PT
    # on T-1. Forecasts issued later are re-issues (e.g. under a newer model)
    # and go to forecasts/reissues.csv, never scorecard.csv. Pre-provenance
    # CSVs are treated as live with generation 'untagged'.
    model_gen, issued_live = "untagged", True
    if "issued_at_utc" in fc.columns:
        model_gen = str(fc.get("model_gen", pd.Series(["untagged"])).iloc[0])
        issued_at = pd.Timestamp(fc["issued_at_utc"].iloc[0])
        deadline = pd.Timestamp(f"{target - timedelta(days=1)} 10:00", tz=LA_TZ)
        issued_live = issued_at <= deadline

    if _load_cache(data_dir / f"lmp_{node}.csv") is None:
        raise SystemExit("No LMP cache. Run `fetch` first.")
    print("[evaluate] refreshing DAM LMP cache for actuals")
    try:
        # Through target+2 (exclusive UTC midnight): the last PT hours of the
        # delivery day carry UTC stamps on target+1. OASIS omits unpublished
        # intervals, so over-asking is harmless.
        lmp = fetch_dam_lmp(node, target - timedelta(days=1), target + timedelta(days=2), data_dir)
    except Exception as e:  # noqa: BLE001 - cached prices may already cover the day
        print(f"[evaluate] WARNING: LMP refresh failed ({e}); using cached prices")
        lmp = _load_cache(data_dir / f"lmp_{node}.csv")

    s = lmp["lmp"]
    pt_idx = s.index.tz_convert(LA_TZ)
    mask = np.array(pt_idx.date) == target
    if not mask.any():
        raise SystemExit(
            f"No DAM actuals for {target} yet. CAISO publishes day D around 13:00 PT "
            f"on D-1; try again after that."
        )
    # Align positionally, not on he_pt: both frames are chronological over the
    # same PT day, and he_pt duplicates on the DST fall-back day (25 hours,
    # two HE 2 rows) would turn a keyed merge into a cartesian join.
    actual = s.to_numpy()[mask]
    if len(actual) != len(fc):
        raise SystemExit(
            f"Actuals incomplete for {target}: {len(actual)} of {len(fc)} hours "
            f"published. CAISO publishes day D around 13:00 PT on D-1; try again after that."
        )
    joined = fc.copy()
    joined["actual"] = actual

    joined["err"] = joined["actual"] - joined["p50"]
    joined["in_band"] = (joined["actual"] >= joined["p10"]) & (joined["actual"] <= joined["p90"])
    print(f"\nScorecard {node} {target} (DAM actual vs forecast, $/MWh)\n")
    print(joined[["he_pt", "p10", "p50", "p90", "actual", "err", "in_band"]].to_string(index=False))
    mae = float(joined["err"].abs().mean())
    bias = float((joined["p50"] - joined["actual"]).mean())
    hit = float(joined["in_band"].mean())
    print(
        f"\n[evaluate] {target}: MAE {mae:.2f} | bias {bias:+.2f} "
        f"| band hit rate {hit:.0%} ({int(joined['in_band'].sum())}/{len(joined)})"
    )

    rows = joined[["he_pt", "p10", "p50", "p90", "actual"]].copy()
    rows.insert(0, "model_gen", model_gen)
    rows.insert(0, "node", node)
    rows.insert(0, "date", str(target))
    if not issued_live:
        # Re-issue: record for the cross-generation comparison table only.
        ri_path = out_dir / "reissues.csv"
        if ri_path.exists():
            old = pd.read_csv(ri_path, dtype={"date": str})
            keep = ((old["date"] != str(target)) | (old["node"] != node)
                    | (old["model_gen"] != model_gen))
            rows = pd.concat([old[keep], rows], ignore_index=True)
        rows = rows.sort_values(["date", "node", "model_gen", "he_pt"], kind="stable")
        rows.to_csv(ri_path, index=False)
        print(f"[evaluate] forecast was issued after the bid deadline (re-issue under "
              f"{model_gen}); recorded to {ri_path}, scorecard untouched")
        return

    # Append to the running scorecard; rerunning a (date, node) replaces its rows.
    sc_path = out_dir / "scorecard.csv"
    if sc_path.exists():
        old = pd.read_csv(sc_path, dtype={"date": str})
        if "node" not in old.columns:  # scorecards from before the node column
            old.insert(1, "node", DEFAULT_NODE)
        if "model_gen" not in old.columns:  # scorecards from before provenance
            old.insert(2, "model_gen", "untagged")
        keep = (old["date"] != str(target)) | (old["node"] != node)
        rows = pd.concat([old[keep], rows], ignore_index=True)
    rows = rows.sort_values(["date", "node", "he_pt"], kind="stable")
    rows.to_csv(sc_path, index=False)
    print(f"[evaluate] scorecard updated -> {sc_path} ({len(rows)} rows)")


def cmd_backtest(args) -> None:
    """Horizon-stratified backtest: simulate issuing at k=1..7 for each of the
    last N delivery days with issue-time feature masking and the same bundle
    selection predict uses. Weather follows --weather-source: seam-vintage
    forecast weather per horizon (default, honest) or ERA5 hindsight."""
    data_dir, model_dir = Path(args.data_dir), Path(args.model_dir)
    near = joblib.load(model_dir / f"dam_{args.node}.joblib")
    far = joblib.load(model_dir / f"dam_{args.node}_far.joblib")
    lmp = _load_cache(data_dir / f"lmp_{args.node}.csv")
    gas = _load_cache(data_dir / "gas_socal_citygate.csv")
    ghg = _load_cache(data_dir / "ghg_allowance.csv")
    load_fc = _load_cache(data_dir / "load_fc_2da.csv")
    ren_fc = _load_cache(data_dir / "ren_fc_dam_SP15.csv")
    if any(x is None for x in (lmp, gas, ghg, load_fc, ren_fc)):
        raise SystemExit("Missing caches. Run `fetch` first.")
    fcst_mode = args.weather_source == "fcst"
    if fcst_mode:
        wxp = _load_cache(data_dir / "weather_prevrun.csv")
        if wxp is None:
            raise SystemExit("Missing weather_prevrun.csv. Run `fetch` first.")
        wx_for_k = {k: select_issue_vintage(wxp, k) for k in range(1, 8)}
    else:
        wx = _load_cache(data_dir / "weather_history.csv")
        if wx is None:
            raise SystemExit("Missing weather_history.csv. Run `fetch` first.")
        wx_for_k = {k: wx for k in range(1, 8)}

    # Near-feature frame exactly as trained; its price-derived features are
    # >= 24h-shifted, i.e. issue-legal at k=1 by construction.
    X = build_features(wx_for_k[1])
    X = X.join(build_lag_features(lmp, X.index))
    X = X.join(build_fuel_features(gas["gas"], ghg["ghg"], X.index))
    X = X.join(build_iso_features(load_fc["load_fc"], ren_fc["solar_fc"], ren_fc["wind_fc"], X.index))
    outages = _load_cache(data_dir / "outages_daily.csv")
    if outages is None:
        raise SystemExit("Missing outages_daily.csv. Run `fetch` first.")
    X = X.join(build_outage_features(outages, X.index, horizon_days=1))
    ds = X.join(lmp["lmp"], how="inner").dropna(subset=near["features"] + ["lmp"])

    la_dates = pd.Index(ds.index.tz_convert(LA_TZ).date)
    # Extended lead-in: the walk-forward layer needs trailing scored days
    # before the first reported one (14 for recentering, 30 for the band).
    days_ext = sorted(set(la_dates))[-(args.days + 35):]
    days = days_ext[-args.days:]
    window = ds[la_dates.isin(days_ext)]
    # The near P50 trained through (dataset max - val_days); rows after that
    # cutoff are out-of-sample for both bundles.
    oos_start = (ds.index.max() - pd.Timedelta(days=90)).date()

    rng = np.random.default_rng(0)
    spot_days = {k: rng.choice(len(days), size=min(10, len(days)), replace=False)
                 for k in range(1, 8)}

    print(f"[backtest] {len(days)} delivery days {days[0]} -> {days[-1]}, horizons k=1..7")
    if fcst_mode:
        print("[backtest] weather: seam-vintage forecast weather per horizon "
              "(issue-available model runs; honest on weather AND price availability)")
    else:
        print("[backtest] NOTE: weather features are ERA5 hindsight; far-horizon rows are "
              "upper bounds on weather quality but honest on price availability")
    print(f"[backtest] NOTE: k=2 scores as far-bundle under the morning-of-issue "
          f"convention (its near-only sources publish the evening before at best)")
    print(f"[backtest] far-bundle pooled validation: "
          f"MAE {far['metrics']['mae_p50']:.2f} | RMSE {far['metrics']['rmse_p50']:.2f} | "
          f"coverage {far['metrics']['band_coverage_p10_p90']:.0%} | "
          f"bias {far['metrics']['bias_p50']:+.2f} | widen {far['conformal_widen']:+.2f}\n")

    print(f"{'':>15}{'--- before (static conformal) ---':<34}{'--- after (recentered) ---':<28}naives (OOS-90)")
    header = (f"{'k':>2} {'bndl':<5} {'rows':>5} "
              f"{'MAE':>6} {'bias':>6} {'cover':>5} | {'MAE':>6} {'bias':>6} {'cover':>5} | "
              f"{'nRec':>6} {'nWk':>6} {'margin':>7}")
    print(header)
    results = {}
    for k in range(1, 8):
        if k == 1:
            rows = window
            bundle = near
        else:
            Fk = build_issue_lag_features(lmp, window.index, horizon_days=k)
            Xk = build_features(wx_for_k[k]).reindex(window.index)
            rows = Xk[WEATHER_FEATURES + CALENDAR_FEATURES].assign(lmp=window["lmp"]).join(Fk)
            rows = rows.join(build_outage_features(outages, rows.index, horizon_days=k))
            rows = rows.dropna(subset=far["features"] + ["lmp"])
            bundle = far

        # Horizon-aware guard + masking spot-checks: recompute sampled days'
        # features from a hard-truncated cache and require exact agreement.
        for di in spot_days[k]:
            T = days[di]
            issue = T - timedelta(days=k)
            boundary = pd.Timestamp(f"{issue + timedelta(days=1)}", tz=LA_TZ)
            lmp_trunc = lmp[lmp.index < boundary]
            assert_day_ahead_safe(T, issue=issue, lmp=lmp_trunc)
            day_idx = rows.index[pd.Index(rows.index.tz_convert(LA_TZ).date) == T]
            if not len(day_idx):
                continue
            if k == 1:
                ref = build_lag_features(lmp_trunc, day_idx)
                cols = [c for c in LAG_FEATURES if c in near["features"]]
            else:
                ref = build_issue_lag_features(lmp_trunc, day_idx, horizon_days=k)
                cols = ISSUE_PRICE_FEATURES
            got = rows.loc[day_idx, cols]
            if not np.allclose(got.to_numpy(), ref[cols].to_numpy(), equal_nan=True):
                raise AssertionError(
                    f"backtest masking violation at k={k}, target {T}: features from "
                    f"full history differ from issue-truncated recomputation"
                )

        y_ser = rows["lmp"]
        base_widen = float(bundle.get("conformal_widen", 0.0))
        raw = estimate_for_frame(bundle, rows, widen=0.0)
        before = estimate_for_frame(bundle, rows)
        after = apply_walk_forward(raw, y_ser, k, base_widen)

        # Two naive baselines, both issue-legal, same lag_recent arithmetic:
        # naive_recent = day T-k (freshest published), naive_weekly = day T-7
        # (weekday-matched; identical to naive_recent at k=7).
        n_rec = build_issue_lag_features(lmp, rows.index, horizon_days=k)["lag_recent"]
        n_wk = build_issue_lag_features(lmp, rows.index, horizon_days=7)["lag_recent"]
        n_raw = pd.DataFrame({"p10": n_wk, "p50": n_wk, "p90": n_wk}, index=rows.index)
        n_eng = apply_walk_forward(n_raw, y_ser, k, 0.0, recenter=False)  # naive engine: band only

        # Walk-forward truncation proof: rebuild the layer with all future
        # days removed and require identical (c, w) at sampled targets.
        for T in [days[i] for i in spot_days[k][:5]]:
            cutoff = T - timedelta(days=k)
            keep = pd.Index(rows.index.tz_convert(LA_TZ).date) <= cutoff
            if keep.sum() < 24:
                continue
            st = _walk_forward_state(raw[keep], y_ser[keep], k, base_widen)
            c_t, w_t = _walk_forward_cw(T, k, st[0], st[1], st[2], base_widen)
            day_m = pd.Index(rows.index.tz_convert(LA_TZ).date) == T
            if not day_m.any():
                continue
            he_day = pd.Index(rows.index.tz_convert(LA_TZ).hour + 1)[day_m]
            c_full = after.loc[day_m, "c"].to_numpy()
            w_full = after.loc[day_m, "w"].to_numpy()
            if not (np.allclose(c_t.reindex(he_day).to_numpy(), c_full)
                    and np.allclose(w_t.reindex(he_day).to_numpy(), w_full)):
                raise AssertionError(
                    f"walk-forward violation at k={k}, target {T}: truncated recomputation "
                    f"of per-hour (c, w) differs from the full run"
                )

        y = y_ser.to_numpy()
        day_arr = pd.Index(rows.index.tz_convert(LA_TZ).date)
        rep = day_arr.isin(days) & (day_arr >= oos_start)
        res = {"n": int(rep.sum())}
        for tag, ee in (("before", before), ("after", after), ("neng", n_eng)):
            yy, e = y[rep], ee[rep]
            res[tag] = {"mae": float(np.mean(np.abs(yy - e["p50"]))),
                        "bias": float(np.mean(e["p50"] - yy)),
                        "cover": float(np.mean((yy >= e["p10"]) & (yy <= e["p90"])))}
        for tag, nn in (("n_rec", n_rec.to_numpy()), ("n_wk", n_wk.to_numpy())):
            ok = rep & ~np.isnan(nn)
            res[tag] = {"mae": float(np.mean(np.abs(y[ok] - nn[ok]))),
                        "bias": float(np.mean(nn[ok] - y[ok]))}
        res["best_naive"] = min(res["n_rec"]["mae"], res["n_wk"]["mae"])
        res["margin"] = res["best_naive"] - res["after"]["mae"]
        results[k] = res
        b, aft = res["before"], res["after"]
        print(f"{k:>2} {'near' if k == 1 else 'far':<5} {res['n']:>5} "
              f"{b['mae']:>6.2f} {b['bias']:>+6.2f} {b['cover']:>5.0%} | "
              f"{aft['mae']:>6.2f} {aft['bias']:>+6.2f} {aft['cover']:>5.0%} | "
              f"{res['n_rec']['mae']:>6.2f} {res['n_wk']['mae']:>6.2f} {res['margin']:>+7.2f}")

    print("\n[backtest] masking + walk-forward spot-checks passed at every horizon")

    # Pre-registered routing rule, applied mechanically: for k in 2..7 the
    # recentered model ships only where it beats best_naive by >= 0.3 MAE with
    # coverage in [70, 95]; otherwise the naive engine ships. k=1 stays near.
    routing = {"1": "model-near"}
    for k in range(2, 8):
        r = results[k]
        ok = r["margin"] >= 0.3 and 0.70 <= r["after"]["cover"] <= 0.95
        routing[str(k)] = "model-far" if ok else "naive"
        why = (f"margin {r['margin']:+.2f} vs best_naive {r['best_naive']:.2f}, "
               f"coverage {r['after']['cover']:.0%}; naive-engine coverage {r['neng']['cover']:.0%}")
        print(f"[routing] k={k}: {routing[str(k)]:<9} ({why})")
    routing_path = Path("routing.json")
    routing_path.write_text(json.dumps(
        {"routing": routing, "rule": "model-far iff margin>=0.3 and cover in [0.70,0.95]",
         "decided_at": str(pd.Timestamp.now(tz='UTC')), "window_days": args.days}, indent=2))
    print(f"[routing] wrote {routing_path}")

    # Horizon curve artifact: recentered model vs best naive OOS MAE by k.
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    ks = list(range(1, 8))
    fig, ax = plt.subplots(figsize=(7, 4))
    ax.plot(ks, [results[k]["after"]["mae"] for k in ks], marker="o", lw=2,
            label="model (recentered)")
    ax.plot(ks, [results[k]["before"]["mae"] for k in ks], marker="o", lw=1, alpha=0.4,
            label="model (before)")
    ax.plot(ks, [results[k]["best_naive"] for k in ks], marker="s", lw=1.5,
            ls="--", color="gray", label="best naive (recent vs weekly)")
    ax.set_xlabel("issue horizon k (days)"); ax.set_ylabel("OOS-90 MAE ($/MWh)")
    ax.set_title(f"CAISO DAM {args.node} - forecast skill by horizon")
    ax.grid(alpha=0.3); ax.legend()
    fig.tight_layout()
    png = Path(args.out_dir) / "horizon_curve.png"
    png.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(png, dpi=150)
    plt.close(fig)
    print(f"[backtest] horizon curve -> {png}")

    k1, k1b = results[1]["after"]["mae"], results[1]["after"]["bias"]
    gates = [
        (f"recentered k=1 MAE {k1:.2f} within 0.05 of 4.13", abs(k1 - 4.13) <= 0.05),
        (f"recentered k=1 |bias| {abs(k1b):.2f} < 1", abs(k1b) < 1.0),
    ]
    for name, ok in gates:
        print(f"[gates] {'PASS' if ok else 'FAIL'}: {name}")


def cmd_compare(args) -> None:
    """Fair old-vs-new near-bundle comparison on seam-vintage inputs.

    Both bundles are scored on seam(lead-1/2) frames because that is what the
    near bundle now trains on AND what serve provides - the ERA5-trained
    baseline is simply evaluated under the same serve conditions it would face
    live. (An earlier rationale called the seam 'a vintage neither trained
    on'; that predates the amended design in which near training moved to the
    seam.) The baseline bundle comes from models/era5_baseline/.
    """
    data_dir, model_dir = Path(args.data_dir), Path(args.model_dir)
    base_path = model_dir / "era5_baseline" / f"dam_{args.node}.joblib"
    if not base_path.exists():
        raise SystemExit(f"No baseline bundle at {base_path}.")
    old_b = joblib.load(base_path)
    new_b = joblib.load(model_dir / f"dam_{args.node}.joblib")

    lmp = _load_cache(data_dir / f"lmp_{args.node}.csv")
    gas = _load_cache(data_dir / "gas_socal_citygate.csv")
    ghg = _load_cache(data_dir / "ghg_allowance.csv")
    load_fc = _load_cache(data_dir / "load_fc_2da.csv")
    ren_fc = _load_cache(data_dir / "ren_fc_dam_SP15.csv")
    wxp = _load_cache(data_dir / "weather_prevrun.csv")
    wx_era5 = _load_cache(data_dir / "weather_history.csv")
    out_cache = _load_cache(data_dir / "outages_daily.csv")

    def near_ds(wx, features):
        X = build_features(wx)
        X = X.join(build_lag_features(lmp, X.index))
        X = X.join(build_fuel_features(gas["gas"], ghg["ghg"], X.index))
        X = X.join(build_iso_features(load_fc["load_fc"], ren_fc["solar_fc"],
                                      ren_fc["wind_fc"], X.index))
        if out_cache is not None and any(f in features for f in OUTAGE_FEATURES):
            X = X.join(build_outage_features(out_cache, X.index, horizon_days=1))
        return X.join(lmp["lmp"], how="inner").dropna(subset=features + ["lmp"])

    def score(bundle, ds):
        va = ds[ds.index > ds.index.max() - pd.Timedelta(days=args.val_days)]
        est = estimate_for_frame(bundle, va)
        y = va["lmp"].to_numpy()
        return {"mae": float(np.mean(np.abs(y - est["p50"]))),
                "rmse": float(np.sqrt(np.mean((y - est["p50"]) ** 2))),
                "bias": float(np.mean(est["p50"] - y)),
                "cover": float(np.mean((y >= est["p10"]) & (y <= est["p90"]))),
                "win": f"{va.index.min():%Y-%m-%d}..{va.index.max():%Y-%m-%d}", "n": len(va)}

    ds_seam = near_ds(select_issue_vintage(wxp, 1), new_b["features"])
    ds_era5 = near_ds(wx_era5, old_b["features"])
    end = min(ds_seam.index.max(), ds_era5.index.max())
    r_os = score(old_b, ds_seam[ds_seam.index <= end])
    r_ns = score(new_b, ds_seam[ds_seam.index <= end])
    r_oe = score(old_b, ds_era5[ds_era5.index <= end])

    print(f"[compare] holdout {r_ns['win']} ({r_ns['n']} rows), seam inputs = serve vintage")
    print(f"{'config':<40}{'MAE':>7}{'RMSE':>7}{'bias':>8}{'cover':>7}")
    for name, r in (("OLD era5-trained  @ seam inputs", r_os),
                    ("NEW fcst-trained  @ seam inputs", r_ns),
                    ("OLD era5-trained  @ ERA5 inputs (ref)", r_oe)):
        print(f"{name:<40}{r['mae']:>7.2f}{r['rmse']:>7.2f}{r['bias']:>+8.2f}{r['cover']:>7.0%}")
    print(f"[compare] hindsight delta (old @ seam minus old @ ERA5): "
          f"{r_os['mae'] - r_oe['mae']:+.2f} $/MWh MAE")
    d_new, d_old = abs(r_ns["cover"] - 0.80), abs(r_os["cover"] - 0.80)
    for name, ok in (
        (f"new beats old on MAE under seam inputs ({r_ns['mae']:.2f} vs {r_os['mae']:.2f})",
         r_ns["mae"] < r_os["mae"]),
        (f"coverage distance to nominal 80% (new {d_new:.0%} vs old {d_old:.0%})", d_new <= d_old),
        (f"new coverage {r_ns['cover']:.0%} in [70%, 95%]", 0.70 <= r_ns["cover"] <= 0.95),
    ):
        print(f"[gates] {'PASS' if ok else 'FAIL'}: {name}")


def cmd_replay(args) -> None:
    """Replay a historical window at horizon k: per-hour P10/P50/P90 vs actual
    with issue-time feature masking, honesty-labeled in/out-of-sample. Output
    goes to its own CSV; scorecard.csv stays live-issued forecasts only."""
    data_dir, model_dir, out_dir = Path(args.data_dir), Path(args.model_dir), Path(args.out_dir)
    start, end = date.fromisoformat(args.start), date.fromisoformat(args.end)
    k = args.k
    if k < 1 or k > 7:
        raise SystemExit("replay supports --k 1..7")

    near = joblib.load(model_dir / f"dam_{args.node}.joblib")
    far_path = model_dir / f"dam_{args.node}_far.joblib"
    far = joblib.load(far_path) if far_path.exists() else None
    bundle = near if k == 1 else far
    if bundle is None:
        raise SystemExit(f"No far bundle for k={k}. Run `train` first.")
    if bundle.get("train_end"):
        train_end = pd.Timestamp(bundle["train_end"]).date()
    else:
        # Older bundles: the P50 trained through cutoff = val_start - 1h. A day
        # counts as in-sample if ANY of its PT hours was trained on.
        cutoff = pd.Timestamp(bundle["metrics"]["val_start"]) - pd.Timedelta(hours=1)
        train_end = cutoff.tz_convert(LA_TZ).date()

    lmp = _load_cache(data_dir / f"lmp_{args.node}.csv")
    gas = _load_cache(data_dir / "gas_socal_citygate.csv")
    ghg = _load_cache(data_dir / "ghg_allowance.csv")
    load_fc = _load_cache(data_dir / "load_fc_2da.csv")
    ren_fc = _load_cache(data_dir / "ren_fc_dam_SP15.csv")
    if any(x is None for x in (lmp, gas, ghg, load_fc, ren_fc)):
        raise SystemExit("Missing caches. Run `fetch` first.")
    if args.weather_source == "fcst":
        wxp = _load_cache(data_dir / "weather_prevrun.csv")
        if wxp is None:
            raise SystemExit("Missing weather_prevrun.csv. Run `fetch` first.")
        wx = select_issue_vintage(wxp, k)
        print("[replay] weather: seam-vintage forecast weather (issue-available runs)")
    else:
        wx = _load_cache(data_dir / "weather_history.csv")
        if wx is None:
            raise SystemExit("Missing weather_history.csv. Run `fetch` first.")
        print("[replay] CAVEAT: weather features are hindsight ERA5 reanalysis, not the "
              "forecast vintage a real issue would have had")

    X = build_features(wx)
    if k == 1:
        X = X.join(build_lag_features(lmp, X.index))
        X = X.join(build_fuel_features(gas["gas"], ghg["ghg"], X.index))
        X = X.join(build_iso_features(load_fc["load_fc"], ren_fc["solar_fc"],
                                      ren_fc["wind_fc"], X.index))
    else:
        X = X.join(build_issue_lag_features(lmp, X.index, horizon_days=k))
    outages = _load_cache(data_dir / "outages_daily.csv")
    if outages is not None and any(f in bundle["features"] for f in OUTAGE_FEATURES):
        X = X.join(build_outage_features(outages, X.index, horizon_days=k))
    ds = X.join(lmp["lmp"], how="inner").dropna(subset=bundle["features"] + ["lmp"])

    la_dates = pd.Index(ds.index.tz_convert(LA_TZ).date)
    rows = ds[(la_dates >= start) & (la_dates <= end)]
    if rows.empty:
        raise SystemExit(f"No complete feature rows in [{start}, {end}]. Caches cover "
                         f"{ds.index.min():%Y-%m-%d}..{ds.index.max():%Y-%m-%d} after warmup.")

    raw = estimate_for_frame(bundle, rows, widen=0.0)
    before = estimate_for_frame(bundle, rows)
    est = apply_walk_forward(raw, rows["lmp"], k, float(bundle.get("conformal_widen", 0.0)))
    naive = build_issue_lag_features(lmp, rows.index, horizon_days=k)["lag_recent"]
    naive_wk = build_issue_lag_features(lmp, rows.index, horizon_days=7)["lag_recent"]
    pt = rows.index.tz_convert(LA_TZ)
    out = pd.DataFrame({
        "date": pt.strftime("%Y-%m-%d"),
        "he_pt": np.asarray(pt.hour + 1),
        "p10": est["p10"].round(2).to_numpy(),
        "p50": est["p50"].round(2).to_numpy(),
        "p90": est["p90"].round(2).to_numpy(),
        "p50_before": before["p50"].round(2).to_numpy(),
        "actual": rows["lmp"].to_numpy(),
        "naive": naive.round(2).to_numpy(),
        "naive_weekly": naive_wk.round(2).to_numpy(),
        "in_sample": np.array([d <= train_end for d in pt.date], dtype=int),
    })
    csv_path = out_dir / f"replay_k{k}_{start}_{end}.csv"
    out_dir.mkdir(parents=True, exist_ok=True)
    out.to_csv(csv_path, index=False)

    def _summary(sub: pd.DataFrame, label: str) -> None:
        if sub.empty:
            print(f"[replay] {label}: no rows")
            return
        err = sub["actual"] - sub["p50"]
        berr = sub["actual"] - sub["p50_before"]
        n_mae = (sub["actual"] - sub["naive"]).abs().mean()
        nw_mae = (sub["actual"] - sub["naive_weekly"]).abs().mean()
        cover = ((sub["actual"] >= sub["p10"]) & (sub["actual"] <= sub["p90"])).mean()
        print(f"[replay] {label}: {len(sub):,} rows, {sub['date'].nunique()} days | "
              f"MAE {err.abs().mean():.2f} (before recentering {berr.abs().mean():.2f}) | "
              f"RMSE {np.sqrt((err ** 2).mean()):.2f} | bias {(-err).mean():+.2f} | "
              f"coverage {cover:.0%} | best_naive MAE {min(n_mae, nw_mae):.2f} "
              f"(recent {n_mae:.2f} / weekly {nw_mae:.2f})")

    print(f"[replay] k={k} ({'near' if k == 1 else 'far'} bundle), train_end {train_end}")
    _summary(out[out["in_sample"] == 1], "in-sample    ")
    _summary(out[out["in_sample"] == 0], "out-of-sample")

    daily = out.assign(abs_err=(out["actual"] - out["p50"]).abs()).groupby("date").agg(
        mae=("abs_err", "mean"), in_sample=("in_sample", "max"))
    worst = daily.sort_values("mae", ascending=False).head(5)
    print("[replay] worst 5 days by MAE:")
    for d, r in worst.iterrows():
        print(f"  {d}  MAE {r['mae']:6.2f}  {'in-sample' if r['in_sample'] else 'OOS'}")

    if args.plot_date:
        pd_ = args.plot_date
        day = out[out["date"] == pd_]
        if day.empty:
            raise SystemExit(f"--plot-date {pd_} not inside the replayed range")
        png = out_dir / f"replay_k{k}_{args.node}_{pd_}.png"
        _plot_curve(day.reset_index(drop=True), args.node, pd_, png,
                    actual=day["actual"].to_numpy())
        print(f"[replay] plotted {pd_} -> {png}")
    print(f"[replay] wrote {csv_path} ({len(out):,} rows); scorecard.csv untouched")


def cmd_predict(args) -> None:
    model_dir, out_dir = Path(args.model_dir), Path(args.out_dir)
    path = model_dir / f"dam_{args.node}.joblib"
    if not path.exists():
        raise SystemExit(f"No trained model at {path}. Run `train` first.")
    bundles = {"near": joblib.load(path)}
    far_path = model_dir / f"dam_{args.node}_far.joblib"
    if far_path.exists():
        bundles["far"] = joblib.load(far_path)

    if args.date:
        target = date.fromisoformat(args.date)
    else:
        target = (pd.Timestamp.now(tz=LA_TZ) + pd.Timedelta(days=1)).date()

    # Engine routing (pre-registered rule, decided by backtest -> routing.json):
    # k=1 always ships the near model; for k>=2 auto follows the routing table.
    k = max((target - pd.Timestamp.now(tz=LA_TZ).date()).days, 1)
    engine = args.engine
    if engine == "auto":
        rp = Path("routing.json")
        if rp.exists() and k >= 2:
            routing = json.loads(rp.read_text()).get("routing", {})
            engine = "naive" if routing.get(str(min(k, 7))) == "naive" else "model"
            print(f"[predict] routing.json: k={k} -> {engine}")
        else:
            engine = "model"
    if engine == "naive":
        predict_naive(target, out_dir, Path(args.data_dir), args.node)
    else:
        predict_date(bundles, target, out_dir, Path(args.data_dir))


def main() -> None:
    p = argparse.ArgumentParser(description="Weather-driven CAISO DAM price estimator")
    p.add_argument("--node", default=DEFAULT_NODE, help="OASIS node (default SP15 trading hub)")
    p.add_argument("--data-dir", default="data")
    p.add_argument("--model-dir", default="models")
    p.add_argument("--out-dir", default="forecasts")
    p.add_argument("--weather-source", choices=("fcst", "era5"), default="fcst",
                   help="training/backtest weather vintage: forecast (default) or ERA5 hindsight")
    sub = p.add_subparsers(dest="cmd", required=True)

    f = sub.add_parser("fetch", help="download historical LMPs and weather")
    f.add_argument("--start", default="2023-01-01")
    f.add_argument("--end", default=None, help="exclusive end date, default today")

    t = sub.add_parser("train", help="fit quantile models on cached data")
    t.add_argument("--val-days", type=int, default=90)
    t.add_argument("--ablation", action="store_true",
                   help="run the cumulative feature-group ablation ladder first")

    pr = sub.add_parser("predict", help="estimate hourly DAM prices for a date")
    pr.add_argument("--date", default=None, help="YYYY-MM-DD, default tomorrow (LA time)")
    pr.add_argument("--engine", choices=("auto", "model", "naive"), default="auto",
                    help="auto follows routing.json (k>=2); model/naive force an engine")

    ev = sub.add_parser("evaluate", help="score a saved forecast against DAM actuals")
    ev.add_argument("--date", default=None, help="delivery date YYYY-MM-DD, default tomorrow (LA time)")

    bt = sub.add_parser("backtest", help="horizon-stratified backtest with issue-time masking")
    bt.add_argument("--days", type=int, default=120, help="delivery days in the window")

    cp = sub.add_parser("compare", help="old-vs-new near bundle on seam-vintage inputs")
    cp.add_argument("--val-days", type=int, default=90)

    rp = sub.add_parser("replay", help="replay a date range vs actuals with honesty labels")
    rp.add_argument("--start", required=True, help="first delivery date YYYY-MM-DD")
    rp.add_argument("--end", required=True, help="last delivery date YYYY-MM-DD (inclusive)")
    rp.add_argument("--k", type=int, default=1, help="issue horizon in days (default 1)")
    rp.add_argument("--plot-date", default=None, help="render this day's band vs actual to PNG")

    sub.add_parser("selftest", help="run pipeline on synthetic data, no network")

    args = p.parse_args()
    if args.cmd == "fetch":
        cmd_fetch(args)
    elif args.cmd == "train":
        cmd_train(args)
    elif args.cmd == "predict":
        cmd_predict(args)
    elif args.cmd == "evaluate":
        cmd_evaluate(args)
    elif args.cmd == "backtest":
        cmd_backtest(args)
    elif args.cmd == "compare":
        cmd_compare(args)
    elif args.cmd == "replay":
        cmd_replay(args)
    elif args.cmd == "selftest":
        selftest()


if __name__ == "__main__":
    sys.exit(main())
