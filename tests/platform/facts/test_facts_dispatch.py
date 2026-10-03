"""The storage book's dispatch on hand-made prices: one LP per complete day, a state of charge
that closes, the throughput cap, idle days that stay in the control table, control totals that
equal `battery_api.settle`, and schedules that depend on the decision prices alone."""

import dataclasses
from datetime import date

import numpy as np
import pandas as pd
import pytest

from caiso_platform import battery_api, schemas
from caiso_platform.facts import dispatch
from caiso_platform.io import read_parquet, write_parquet
from caiso_platform.timeutil import pt_day_hours_utc

NODE = "TH_SP15_GEN-APND"
MARKET_TZ = "America/Los_Angeles"
ASSET = {"power": 100.0, "energy": 400.0, "rte": 0.86, "cycles": 1.0, "deg": 3.0, "soc0": 0.5}


def shaped_prices(start_utc, end_utc, *, seed=0, amplitude=25.0):
    """A day-ahead price series with a cheap night and an expensive evening, per UTC hour."""
    idx = pd.date_range(start_utc, end_utc, freq="h", tz="UTC", inclusive="left")
    rng = np.random.default_rng(seed)
    clock = idx.tz_convert(MARKET_TZ).hour.to_numpy()
    values = 40 + amplitude * np.sin((clock - 8) / 24 * 2 * np.pi) + rng.normal(0, 2, len(idx))
    return pd.Series(values, index=idx, name="lmp")


def test_soc_recursion_closes_and_returns_to_the_initial_state():
    prices = shaped_prices("2026-06-01 07:00", "2026-06-04 07:00")
    out = dispatch.dispatch_days(prices, ASSET)
    assert sorted(set(out["target_date"])) == [date(2026, 6, 1), date(2026, 6, 2), date(2026, 6, 3)]
    sq = np.sqrt(ASSET["rte"])
    for _, day in out.groupby("target_date"):
        steps = sq * day["charge_mw"].to_numpy() - day["discharge_mw"].to_numpy() / sq
        expected = ASSET["soc0"] * ASSET["energy"] + np.cumsum(steps)
        np.testing.assert_allclose(day["soc_mwh"].to_numpy(), expected, atol=1e-9)
        assert day["soc_mwh"].iloc[-1] == pytest.approx(ASSET["soc0"] * ASSET["energy"], abs=1e-4)
        assert day["soc_mwh"].min() >= -1e-5 and day["soc_mwh"].max() <= ASSET["energy"] + 1e-5
        assert list(day["hour_seq"]) == list(range(1, 25))
    assert out["discharge_mw"].sum() > 0


def test_throughput_cap_and_power_bounds_hold_every_day():
    prices = shaped_prices("2026-06-01 07:00", "2026-06-08 07:00", amplitude=60.0)
    out = dispatch.dispatch_days(prices, ASSET)
    daily = out.groupby("target_date")["discharge_mw"].sum()
    assert (daily <= ASSET["cycles"] * ASSET["energy"] + 1e-5).all()
    assert (daily > 0).any()
    assert out["charge_mw"].between(-1e-5, ASSET["power"] + 1e-5).all()
    assert out["discharge_mw"].between(-1e-5, ASSET["power"] + 1e-5).all()


def test_partial_days_and_days_with_a_nan_are_skipped():
    # Starts 03:00 UTC = 20:00 Pacific on 05-31 (partial), ends 19:00 UTC on 06-04 (partial).
    prices = shaped_prices("2026-06-01 03:00", "2026-06-04 19:00")
    prices[pd.Timestamp("2026-06-02 15:00", tz="UTC")] = np.nan
    out = dispatch.dispatch_days(prices, ASSET)
    assert sorted(set(out["target_date"])) == [date(2026, 6, 1), date(2026, 6, 3)]
    assert dispatch.dispatch_days(prices.iloc[:5], ASSET).empty


@pytest.mark.parametrize(("day", "n_hours"), [(date(2026, 3, 8), 23), (date(2025, 11, 2), 25)])
def test_dst_days_dispatch_with_their_own_hour_count(day, n_hours):
    hours = pt_day_hours_utc(day)
    prices = shaped_prices(hours[0], hours[-1] + pd.Timedelta(hours=1))
    out = dispatch.dispatch_days(prices, ASSET)
    assert len(out) == n_hours
    assert list(out["hour_seq"]) == list(range(1, n_hours + 1))
    assert out["ts_utc"].is_unique
    assert out["soc_mwh"].iloc[-1] == pytest.approx(ASSET["soc0"] * ASSET["energy"], abs=1e-4)


def test_an_idle_day_keeps_its_control_row_with_zero_energy():
    hours = pt_day_hours_utc(date(2026, 6, 1))
    flat = pd.Series(30.0, index=hours, name="lmp")
    out = dispatch.dispatch_days(flat, ASSET)
    assert len(out) == 24
    assert out["charge_mw"].abs().max() < 1e-9 and out["discharge_mw"].abs().max() < 1e-9
    control = dispatch.control_totals(out, flat, ASSET)
    assert len(control) == 1
    row = control.iloc[0]
    assert row["n_hours"] == 24
    assert row["charge_mwh"] == 0.0 and row["discharge_mwh"] == 0.0
    assert row["settle_usd"] == 0.0


def test_control_total_equals_battery_api_settle_on_the_actual_prices():
    decision = shaped_prices("2026-06-01 07:00", "2026-06-04 07:00", seed=1)
    actual = shaped_prices("2026-06-01 07:00", "2026-06-04 07:00", seed=2)
    out = dispatch.dispatch_days(decision, ASSET)
    control = dispatch.control_totals(out, actual, ASSET).set_index("target_date")
    for day, g in out.groupby("target_date"):
        c, d = g["charge_mw"].to_numpy(), g["discharge_mw"].to_numpy()
        da = actual.reindex(g["ts_utc"]).to_numpy()
        assert control.at[day, "settle_usd"] == pytest.approx(battery_api.settle(c, d, da, 3.0))
        assert control.at[day, "discharge_mwh"] == pytest.approx(d.sum())
        assert control.at[day, "charge_mwh"] == pytest.approx(c.sum())
    # A day whose actual prices are not all published has no settlement figure.
    missing = actual[actual.index < pt_day_hours_utc(date(2026, 6, 3))[5]]
    control = dispatch.control_totals(out, missing, ASSET).set_index("target_date")
    assert control.loc[[date(2026, 6, 1), date(2026, 6, 2)], "settle_usd"].notna().all()
    assert np.isnan(control.at[date(2026, 6, 3), "settle_usd"])


def test_schedules_rebuilt_from_the_forecast_alone_are_identical():
    """Eight seeded days re-solved from a frame that holds only the decision prices give the
    same dispatch as the full run: nothing in the schedule depends on the actual price."""
    decision = shaped_prices("2026-05-01 07:00", "2026-06-01 07:00", seed=3)
    actual = shaped_prices("2026-05-01 07:00", "2026-06-01 07:00", seed=4)
    full = dispatch.dispatch_days(decision, ASSET)
    frame = pd.DataFrame({"p50": decision, "actual": actual})
    forecast_only = frame.drop(columns="actual")
    rng = np.random.default_rng(0)
    days = sorted(set(full["target_date"]))
    for day in rng.choice(days, size=8, replace=False):
        hours = pt_day_hours_utc(day)
        c, d = battery_api.optimize_day(forecast_only["p50"].reindex(hours).to_numpy(), **ASSET)
        committed = full[full["target_date"] == day]
        assert np.allclose(c, committed["charge_mw"], atol=1e-6)
        assert np.allclose(d, committed["discharge_mw"], atol=1e-6)


def issued_rows(target, issued_pt, p50):
    ts = pt_day_hours_utc(target)
    n = len(ts)
    return pd.DataFrame(
        {
            "file_name": f"dam_{NODE}_{target}.csv",
            "node": NODE,
            "target_date": target,
            "is_reissue_file": False,
            "row_in_file": pd.array(np.arange(1, n + 1), dtype="Int32"),
            "hour_seq": pd.array(np.arange(1, n + 1), dtype="Int32"),
            "ts_utc": ts,
            "interval_start_pt": ts.tz_convert(MARKET_TZ).strftime("%Y-%m-%d %H:%M"),
            "he_pt": pd.array(np.asarray(ts.tz_convert(MARKET_TZ).hour) + 1, dtype="Int32"),
            "p10": p50.to_numpy() - 5,
            "p50": p50.to_numpy(),
            "p90": p50.to_numpy() + 9,
            "issued_at_utc": pd.Series(
                [pd.Timestamp(issued_pt, tz=MARKET_TZ)] * n, dtype="datetime64[ns, UTC]"
            ),
            "model_gen": "fcst@2026-07-06+wf",
            "n_rows_in_file": pd.array([n] * n, dtype="Int32"),
            "expected_hours": pd.array([n] * n, dtype="Int32"),
        }
    )


def replay_rows(target, p50, *, in_sample=False):
    ts = pt_day_hours_utc(target)
    n = len(ts)
    return pd.DataFrame(
        {
            "file_name": "replay_k1_2026-03-01_2026-08-28.csv",
            "horizon_days": pd.array([1] * n, dtype="Int32"),
            "node": NODE,
            "target_date": target,
            "row_in_day": pd.array(np.arange(1, n + 1), dtype="Int32"),
            "hour_seq": pd.array(np.arange(1, n + 1), dtype="Int32"),
            "ts_utc": ts,
            "he_pt": pd.array(np.asarray(ts.tz_convert(MARKET_TZ).hour) + 1, dtype="Int32"),
            "p10": p50.to_numpy() - 5,
            "p50": p50.to_numpy(),
            "p90": p50.to_numpy() + 9,
            "p50_before": p50.to_numpy(),
            "actual": p50.to_numpy() + 1,
            "naive_recent": p50.to_numpy() - 1,
            "naive_weekly": p50.to_numpy() - 2,
            "in_sample": in_sample,
            "n_rows_in_day": pd.array([n] * n, dtype="Int32"),
            "expected_hours": pd.array([n] * n, dtype="Int32"),
            "is_complete_day": True,
        }
    )


@pytest.fixture
def crafted_ctx(tmp_ctx, tmp_path):
    """A 19-day day-ahead cache ending at 00:00 UTC on 06-20 (17:00 Pacific on 06-19: that day
    is partial), two replay days of which one is in sample, and a live issue for 06-19 whose
    day-ahead prices are not all in the cache."""
    data = tmp_path / "data"
    data.mkdir()
    cache = shaped_prices("2026-06-01 07:00", "2026-06-20").to_frame()
    cache["mcc"] = 0.0
    cache.to_csv(data / f"lmp_{NODE}.csv", index_label="ts_utc")
    ctx = dataclasses.replace(tmp_ctx, data_dir=data)
    p50 = shaped_prices("2026-06-01 07:00", "2026-06-21", seed=9)
    replay = pd.concat(
        [
            replay_rows(date(2026, 6, 10), p50.reindex(pt_day_hours_utc(date(2026, 6, 10)))),
            replay_rows(
                date(2026, 6, 11),
                p50.reindex(pt_day_hours_utc(date(2026, 6, 11))),
                in_sample=True,
            ),
        ],
        ignore_index=True,
    )
    write_parquet("replay_forecasts", replay[schemas.column_names("replay_forecasts")], ctx)
    issued = issued_rows(
        date(2026, 6, 19), "2026-06-18 09:40", p50.reindex(pt_day_hours_utc(date(2026, 6, 19)))
    )
    write_parquet("issued_forecasts", issued[schemas.column_names("issued_forecasts")], ctx)
    return ctx


def test_build_lands_every_strategy_with_stamped_parameters_and_a_pending_live_day(crafted_ctx):
    results = dispatch.build(crafted_ctx)
    assert [r.table for r in results] == ["battery_dispatch", "battery_dispatch_control"]
    control = read_parquet("battery_dispatch_control", crafted_ctx)
    assert list(control.columns) == schemas.column_names("battery_dispatch_control")
    days = control.groupby(["strategy_id", "forecast_source"])["target_date"].agg(
        ["min", "max", "size"]
    )
    # Complete cache days are 06-01 .. 06-18; the naive series lack their first 1 and 7 days.
    assert days.loc[("perfect_foresight", "none")].tolist() == [
        date(2026, 6, 1),
        date(2026, 6, 18),
        18,
    ]
    assert days.loc[("naive_recent", "none")].tolist() == [date(2026, 6, 2), date(2026, 6, 18), 17]
    assert days.loc[("naive_weekly", "none")].tolist() == [date(2026, 6, 8), date(2026, 6, 18), 11]
    assert days.loc[("model_p50", "replay")].tolist() == [date(2026, 6, 10), date(2026, 6, 10), 1]
    assert days.loc[("model_p50", "live")].tolist() == [date(2026, 6, 19), date(2026, 6, 19), 1]
    stamped = control[
        ["power_mw", "energy_mwh", "rte", "cycles_per_day", "degradation_usd_mwh", "soc0_frac"]
    ]
    assert (stamped.drop_duplicates().to_numpy() == [[100.0, 400.0, 0.86, 1.0, 3.0, 0.5]]).all()
    assert (control["asset_id"] == "bess_sp15_100mw_4h").all()
    live = control[control["forecast_source"] == "live"].iloc[0]
    assert np.isnan(live["settle_usd"]) and live["n_hours"] == 24
    assert control[control["forecast_source"] != "live"]["settle_usd"].notna().all()
    hourly = read_parquet("battery_dispatch", crafted_ctx)
    assert list(hourly.columns) == schemas.column_names("battery_dispatch")
    assert len(hourly) == control["n_hours"].sum()
    assert (hourly["node"] == NODE).all()
    key = ["asset_id", "strategy_id", "forecast_source", "ts_utc"]
    assert not hourly.duplicated(key).any()


def test_build_writes_empty_typed_files_without_a_price_cache(tmp_ctx, tmp_path):
    data = tmp_path / "data"
    data.mkdir()
    ctx = dataclasses.replace(tmp_ctx, data_dir=data)
    assert [r.rows for r in dispatch.build(ctx)] == [0, 0]
