"""The hourly real-time price in the warehouse equals a pandas mean of the four fifteen-minute
intervals read straight from the committed files, and every day-ahead hour keeps its row."""

import pandas as pd
import pytest

from caiso_platform.ingest import fmm

pytestmark = pytest.mark.warehouse


def _hourly_from_files(ctx) -> pd.DataFrame:
    rows = fmm.read_rows(ctx.lake_raw_dir / "fmm_lmp" / ctx.node)
    ts = pd.to_datetime(rows["ts_utc"], utc=True)
    hourly = rows.groupby(ts.dt.floor("h"))["lmp"].agg(["count", "mean"])
    return hourly[hourly["count"] == 4]


@pytest.mark.parametrize("fixture", ["warehouse", "warehouse_steady"])
def test_hourly_rt_price_is_the_mean_of_four_intervals_in_the_files(request, fixture):
    wh = request.getfixturevalue(fixture)
    expected = _hourly_from_files(wh.ctx)
    assert len(expected) > 1000
    built = wh.query(
        "select ts_utc, rt_fmm_lmp_usd_mwh, n_intervals from intermediate.int_prices__fmm_hourly "
        "where n_intervals = 4 order by ts_utc"
    )
    built["ts_utc"] = built["ts_utc"].dt.tz_convert("UTC")
    merged = expected.join(built.set_index("ts_utc"), how="outer")
    assert merged["mean"].notna().all() and merged["rt_fmm_lmp_usd_mwh"].notna().all()
    assert (merged["mean"] - merged["rt_fmm_lmp_usd_mwh"]).abs().max() < 1e-9
    short = wh.query(
        "select count(*) as n from intermediate.int_prices__fmm_hourly where n_intervals < 4"
    )
    assert (
        short["n"].iloc[0] + len(expected)
        == wh.query("select count(*) as n from intermediate.int_prices__fmm_hourly")["n"].iloc[0]
    )


@pytest.mark.parametrize("fixture", ["warehouse", "warehouse_steady"])
def test_hourly_price_table_has_exactly_the_day_ahead_rows(request, fixture):
    wh = request.getfixturevalue(fixture)
    cache = pd.read_csv(wh.ctx.data_dir / f"lmp_{wh.ctx.node}.csv")
    counts = wh.query(
        "select count(*) as n, "
        "count(*) filter (where rt_price_status = 'missing') as missing, "
        "count(*) filter (where n_fmm_intervals = 0) as none, "
        "count(*) filter (where rt_fmm_lmp_usd_mwh is null) as unpriced, "
        "count(*) filter (where dart_usd_mwh is null) as no_spread "
        "from marts.fct_prices_hourly"
    ).iloc[0]
    assert counts["n"] == len(cache)
    assert counts["unpriced"] == counts["no_spread"] >= counts["missing"] >= counts["none"]
    assert counts["unpriced"] < counts["n"]


def test_spread_is_day_ahead_minus_real_time_on_every_priced_hour(warehouse):
    bad = warehouse.query(
        "select count(*) as n from marts.fct_prices_hourly "
        "where rt_fmm_lmp_usd_mwh is not null "
        "and abs(dart_usd_mwh - (da_lmp_usd_mwh - rt_fmm_lmp_usd_mwh)) > 1e-9"
    )
    assert bad["n"].iloc[0] == 0
