"""The core marts against the forecaster's own Python: Pacific labels against pandas, the seeds
against the constants in the forecaster, the weather vintage against select_issue_vintage,
and the TB4 spread against battery_sim.py."""

import re
import subprocess
import sys
import warnings
from datetime import date, timedelta

import joblib
import numpy as np
import pandas as pd
import pytest

from caiso_platform import estimator_api
from caiso_platform.paths import REPO_ROOT, default_context
from caiso_platform.seeds import read_seed

pytestmark = pytest.mark.warehouse

MARKET_TZ = "America/Los_Angeles"
BOTH_BUILDS = pytest.mark.parametrize("fixture", ["warehouse", "warehouse_steady"])
WEATHER_COLUMNS = {
    "temperature_2m": "temperature_c",
    "relative_humidity_2m": "relative_humidity_pct",
    "shortwave_radiation": "shortwave_radiation_wm2",
    "wind_speed_10m": "wind_speed_10m_ms",
    "cloud_cover": "cloud_cover_pct",
}


@BOTH_BUILDS
def test_pacific_labels_of_every_price_row_equal_pandas(request, fixture):
    wh = request.getfixturevalue(fixture)
    rows = wh.query("select ts_utc, opr_date, hour_seq, he_pt from marts.fct_dam_prices_hourly")
    local = rows["ts_utc"].dt.tz_convert(MARKET_TZ)
    assert (rows["he_pt"] == local.dt.hour + 1).all()
    assert (pd.to_datetime(rows["opr_date"]).dt.date == local.dt.date).all()
    # hour_seq counts hours since Pacific midnight of the operating date (the first cached day
    # is partial, so it does not start at 1).
    midnight = pd.to_datetime(local.dt.date).dt.tz_localize(MARKET_TZ).dt.tz_convert("UTC")
    assert (rows["hour_seq"] == (rows["ts_utc"] - midnight) // pd.Timedelta(hours=1) + 1).all()


def test_weather_sites_seed_equals_the_forecaster_constants():
    seed = read_seed("weather_sites")
    expected = pd.DataFrame(
        [(n, "load_city", lat, lon, w) for n, lat, lon, w in estimator_api.LOAD_CITIES]
        + [(n, "wind", lat, lon, np.nan) for n, lat, lon in estimator_api.WIND_SITES]
        + [(n, "solar", lat, lon, np.nan) for n, lat, lon in estimator_api.SOLAR_SITES],
        columns=["site", "role", "latitude", "longitude", "load_weight"],
    )
    pd.testing.assert_frame_equal(seed, expected, check_dtype=False)
    assert seed["load_weight"].sum() == pytest.approx(1.0)


def test_weather_site_dimension_carries_the_seed(warehouse):
    dim = warehouse.query("select * from marts.dim_weather_site order by site")
    seed = read_seed("weather_sites").sort_values("site").reset_index(drop=True)
    assert dim["site"].tolist() == seed["site"].tolist()
    assert dim["site_role"].tolist() == seed["role"].tolist()
    assert dim["load_weight"].sum() == pytest.approx(1.0)


def test_oos_selection_window_starts_the_day_after_the_near_bundle_train_end():
    ctx = default_context()
    with warnings.catch_warnings():
        # joblib's numpy pickle sets array shapes in place, which numpy 2.5 deprecates.
        warnings.simplefilter("ignore", DeprecationWarning)
        bundle = joblib.load(ctx.models_dir / f"dam_{ctx.node}.joblib")
    train_end = pd.Timestamp(bundle["train_end"]).date()
    assert train_end == date(2026, 4, 5)
    windows = read_seed("evaluation_windows").set_index("window_id")
    start = pd.Timestamp(windows.loc["oos_selection", "start_date"]).date()
    assert start - timedelta(days=1) == train_end
    # Every replay window is out of sample: none starts on or before train_end.
    replay = windows[windows["basis"] == "replay"]
    assert (pd.to_datetime(replay["start_date"]).dt.date > train_end).all()


@BOTH_BUILDS
def test_k1_issue_vintage_equals_select_issue_vintage_on_every_cell(request, fixture):
    wh = request.getfixturevalue(fixture)
    cache = estimator_api.load_cache(wh.ctx.data_dir / "weather_prevrun.csv")
    expected = estimator_api.select_issue_vintage(cache, 1).astype(float)
    rows = wh.query(
        "select ts_utc, site, temperature_c, relative_humidity_pct, shortwave_radiation_wm2, "
        "wind_speed_10m_ms, cloud_cover_pct from marts.fct_weather_forecast_hourly "
        "where is_k1_issue_vintage"
    )
    assert len(rows) == len(expected) * expected.columns.str.split("__").str[1].nunique()
    wide = pd.concat(
        [
            rows.pivot(index="ts_utc", columns="site", values=col).add_prefix(f"{var}__")
            for var, col in WEATHER_COLUMNS.items()
        ],
        axis=1,
    ).astype(float)
    wide.index = wide.index.tz_convert("UTC")
    wide = wide.reindex(index=expected.index, columns=expected.columns)
    pd.testing.assert_frame_equal(wide, expected, check_names=False)


@BOTH_BUILDS
def test_mean_tb4_spread_equals_battery_sim(request, fixture, tmp_path):
    wh = request.getfixturevalue(fixture)
    argv = ["--data-dir", str(wh.ctx.data_dir), "--out-dir", str(tmp_path), "tb4"]
    proc = subprocess.run(
        [sys.executable, "battery_sim.py", *argv],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=True,
    )
    match = re.search(
        r"\[tb4\] (\d+) days .*\n\[tb4\] mean TB4 spread ([-\d.]+) \$/MWh", proc.stdout
    )
    assert match, proc.stdout
    n_days, printed = int(match.group(1)), float(match.group(2))
    mart = wh.query(
        "select count(tb4_spread_usd_mwh) as n, avg(tb4_spread_usd_mwh) as mean_tb4 "
        "from marts.fct_dam_prices_daily where n_hours >= 8"
    ).iloc[0]
    assert mart["n"] == n_days
    assert round(float(mart["mean_tb4"]), 2) == printed


def test_daily_prices_hold_one_row_per_priced_day(warehouse):
    daily = warehouse.query(
        "select count(*) as n_days, sum(n_hours) as n_hours, sum(n_negative_hours) as n_negative "
        "from marts.fct_dam_prices_daily"
    ).iloc[0]
    hourly = warehouse.query(
        "select count(distinct opr_date) as n_days, count(*) as n_hours, "
        "count(*) filter (where lmp_usd_mwh < 0) as n_negative from marts.fct_dam_prices_hourly"
    ).iloc[0]
    assert daily.tolist() == hourly.tolist()


def test_fundamentals_spine_is_the_priced_hours(warehouse):
    counts = warehouse.query(
        "select (select count(*) from marts.fct_market_fundamentals_hourly) as fundamentals, "
        "(select count(distinct ts_utc) from marts.fct_dam_prices_hourly) as prices, "
        "(select count(*) from marts.fct_market_fundamentals_hourly "
        " where net_load_forecast_mw <> load_forecast_mw - solar_forecast_mw - wind_forecast_mw) "
        "as bad_net_load"
    ).iloc[0]
    assert counts["fundamentals"] == counts["prices"] and counts["bad_net_load"] == 0
    # The temperature is a load-weighted blend of the five cities' k=1 vintage: recompute one hour.
    sample = warehouse.query(
        "select f.ts_utc, f.load_weighted_temperature_c, "
        "sum(w.temperature_c * s.load_weight) / sum(s.load_weight) as recomputed "
        "from marts.fct_market_fundamentals_hourly f "
        "join marts.fct_weather_forecast_hourly w using (ts_utc) "
        "join marts.dim_weather_site s using (site) "
        "where w.is_k1_issue_vintage and s.site_role = 'load_city' "
        "and f.load_weighted_temperature_c is not null "
        "group by f.ts_utc, f.load_weighted_temperature_c"
    )
    assert len(sample) > 0
    assert np.allclose(sample["recomputed"], sample["load_weighted_temperature_c"])
