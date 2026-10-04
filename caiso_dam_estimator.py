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
from caiso_dam.cli import cmd_fetch, cmd_train, main


if __name__ == "__main__":
    sys.exit(main())
