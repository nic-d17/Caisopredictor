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
from caiso_dam.predict import (
    _refresh_source, predict_date, _trailing_issue_rows, predict_naive, _emit_forecast, cmd_predict,
)
from caiso_dam.evaluation import cmd_evaluate
from caiso_dam.backtest import cmd_backtest, cmd_compare, cmd_replay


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
