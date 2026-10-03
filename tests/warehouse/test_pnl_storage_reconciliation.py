"""The storage book against the existing simulator: `battery_sim.run_sim` on the build's own
replay file reproduces the mart's daily net PnL per strategy, and `battery_sim.summarize` on a
frame built from the dispatch control table (one row per day, idle days at zero) reproduces the
per-window figures, which is what proves that idle days count. Expected values are computed at
test time from the build's own files; nothing is hard-coded and nothing compares the two
builds with each other."""

import re
from datetime import date

import numpy as np
import pandas as pd
import pytest

from caiso_platform import battery_api
from caiso_platform.io import read_parquet
from caiso_platform.seeds import read_seed
from caiso_platform.timeutil import pt_day_hours_utc

pytestmark = pytest.mark.warehouse

REPLAY_K1 = re.compile(r"^replay_k1_\d{4}-\d{2}-\d{2}_\d{4}-\d{2}-\d{2}\.csv$")
SIM_COLUMNS = {"perfect": "perfect_foresight", "model": "model_p50", "naive": "naive_weekly"}


def _battery(ctx) -> dict:
    row = read_seed("battery_assets", ctx).iloc[0]
    return {
        "power": float(row["power_mw"]),
        "energy": float(row["energy_mwh"]),
        "rte": float(row["rte"]),
        "cycles": float(row["cycles_per_day"]),
        "deg": float(row["degradation_usd_mwh"]),
        "soc0": float(row["soc0_frac"]),
    }


def _replay_k1(ctx) -> pd.DataFrame:
    files = [p for p in (ctx.derived_dir / "replay").iterdir() if REPLAY_K1.match(p.name)]
    assert len(files) == 1, files
    return pd.read_csv(files[0], dtype={"date": str})


def _daily_net(wh, strategy_id, forecast_source) -> pd.Series:
    frame = wh.query(
        "select opr_date, net_pnl_usd from marts.fct_pnl_daily "
        f"where book = 'storage' and strategy_id = '{strategy_id}' "
        f"and forecast_source = '{forecast_source}' and is_fully_settled"
    )
    return frame.set_index(pd.to_datetime(frame["opr_date"]).dt.date)["net_pnl_usd"]


@pytest.mark.parametrize("fixture", ["warehouse", "warehouse_steady"])
def test_daily_net_pnl_equals_run_sim_on_the_replay_file(request, fixture):
    wh = request.getfixturevalue(fixture)
    replay = _replay_k1(wh.ctx)
    out_of_sample = replay[replay["in_sample"] == 0]
    sim = battery_api.run_sim(out_of_sample, _battery(wh.ctx))
    sim = sim.set_index(sim["date"].map(date.fromisoformat))
    # run_sim optimises a partial day as a short day; the books hold complete days only.
    rows = out_of_sample.groupby("date").size()
    complete = {d for d, n in rows.items() if n == len(pt_day_hours_utc(date.fromisoformat(d)))}
    complete = {date.fromisoformat(d) for d in complete}
    assert len(sim) > 100
    for column, strategy_id in SIM_COLUMNS.items():
        source = "replay" if strategy_id == "model_p50" else "none"
        mart = _daily_net(wh, strategy_id, source)
        common = sim.index.intersection(mart.index.intersection(list(complete)))
        assert len(common) > 100, strategy_id
        np.testing.assert_allclose(
            mart.loc[common].to_numpy(float),
            sim.loc[common, column].to_numpy(float),
            atol=0.01,
            rtol=0,
            err_msg=strategy_id,
        )
    # The replay position-days are exactly the complete out-of-sample days the simulator priced.
    model = _daily_net(wh, "model_p50", "replay")
    assert set(model.index) == set(sim.index.intersection(list(complete)))


def _control_frame(ctx, days) -> pd.DataFrame:
    """One row per day of `days` with the settled control totals of the three history
    strategies, under the column names `summarize` expects (model = naive_recent)."""
    control = read_parquet("battery_dispatch_control", ctx)
    control = control[control["forecast_source"] == "none"]
    wide = control.pivot(index="target_date", columns="strategy_id", values="settle_usd")
    wide = wide.loc[wide.index.isin(days)]
    frame = pd.DataFrame(
        {
            "perfect": wide["perfect_foresight"],
            "model": wide["naive_recent"],
            "naive": wide["naive_weekly"],
        }
    )
    return frame.dropna()


@pytest.mark.parametrize("fixture", ["warehouse", "warehouse_steady"])
def test_history_windows_equal_summarize_on_the_control_table(request, fixture):
    wh = request.getfixturevalue(fixture)
    ctx = wh.ctx
    power = _battery(ctx)["power"]
    windows = read_seed("evaluation_windows", ctx)
    windows = windows[windows["basis"] == "history"]
    assert len(windows) == 4
    report = wh.query(
        "select window_id, strategy_id, n_days, usd_per_mw_day, usd_per_kw_year "
        "from marts.rpt_storage_strategy_summary where forecast_source = 'none'"
    ).set_index(["window_id", "strategy_id"])
    for _, w in windows.iterrows():
        start, end = date.fromisoformat(w["start_date"]), date.fromisoformat(w["end_date"])
        days = pd.date_range(start, end, freq="D").date
        frame = _control_frame(ctx, set(days))
        assert len(frame) > 0, w["window_id"]
        out = battery_api.summarize(frame, power, w["window_id"])
        for column, strategy_id in (
            ("perfect", "perfect_foresight"),
            ("model", "naive_recent"),
            ("naive", "naive_weekly"),
        ):
            row = report.loc[(w["window_id"], strategy_id)]
            assert row["n_days"] == out["days"], (w["window_id"], strategy_id)
            assert row["usd_per_mw_day"] == pytest.approx(out[column]["mw_day"], rel=1e-9)
            if w["window_id"] in ("cy2024", "cy2025"):
                assert row["usd_per_kw_year"] == pytest.approx(out[column]["kw_yr"], rel=1e-9)
            else:
                assert pd.isna(row["usd_per_kw_year"])


@pytest.mark.parametrize("fixture", ["warehouse", "warehouse_steady"])
def test_idle_days_are_position_days_with_zero_dollars(request, fixture):
    wh = request.getfixturevalue(fixture)
    idle = wh.query(
        "select count(*) as n from marts.fct_pnl_daily "
        "where book = 'storage' and strategy_id = 'perfect_foresight' and is_fully_settled "
        "and n_lines = 0 and net_pnl_usd = 0 and energy_sold_mwh = 0"
    )["n"].iloc[0]
    control = read_parquet("battery_dispatch_control", wh.ctx)
    expected = control[
        (control["strategy_id"] == "perfect_foresight") & (control["discharge_mwh"] < 1e-9)
    ]
    assert idle == len(expected) > 0
