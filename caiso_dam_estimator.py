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

from caiso_dam.config import (
    LA_TZ, DEFAULT_NODE, LOAD_CITIES, WIND_SITES, SOLAR_SITES, HOURLY_VARS, GAS_FUEL_REGIONS,
    OASIS_URL, OASIS_CHUNK_DAYS, OASIS_SLEEP_SECONDS, ARCHIVE_LAG_DAYS, HISTFCST_LAG_DAYS,
    PREVRUN_START, PREVRUN_VARS, SEAM_UTC_HOUR, WEATHER_FEATURES, CALENDAR_FEATURES, LAG_FEATURES,
    FUEL_FEATURES, ISO_FEATURES, OUTAGE_FEATURES, FEATURES, ISSUE_PRICE_FEATURES, FAR_FEATURES,
    FAR_TRAIN_HORIZONS, OUTAGE_URL, _all_sites,
)
from caiso_dam.cache import _save_cache, load_cache, _load_cache
from caiso_dam.session import SESSION
from caiso_dam.oasis import (
    _oasis_chunk, _parse_oasis_lmp, _fetch_oasis_cached, fetch_dam_lmp, _parse_gas, _parse_ghg,
    fetch_gas_prices, fetch_ghg_prices, _parse_load_fc, _parse_ren_fc, fetch_load_forecast,
    fetch_ren_forecast,
)
from caiso_dam.outages import fetch_outages
from caiso_dam.weather import (
    _openmeteo_request, _fetch_openmeteo_cached, fetch_weather_history, fetch_weather_histfcst,
    fetch_weather_prevrun, fetch_weather_forecast,
)
from caiso_dam.vintage import select_issue_vintage
from caiso_dam.features import (
    build_outage_features, build_features, build_lag_features, build_issue_lag_features,
    build_far_dataset, build_iso_features, build_fuel_features,
)
from caiso_dam.walkforward import (
    estimate_for_frame, RECENTER_DAYS, RECENTER_MIN, RECENTER_H_DAYS, RECENTER_H_MIN,
    TRAILCONF_DAYS, TRAILCONF_MIN, HE_ALL, HOUR_BLOCK, _walk_forward_cw, _walk_forward_state,
    apply_walk_forward,
)
from caiso_dam.guards import assert_day_ahead_safe
from caiso_dam.plotting import _plot_curve
from caiso_dam.training import _make_model, train_models, run_ablation, _load_training_weather
from caiso_dam.selftest import selftest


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
