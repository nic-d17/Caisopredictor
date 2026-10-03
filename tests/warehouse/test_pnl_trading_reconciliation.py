"""The trading book against a short pandas settlement: the landed bids, the day-ahead cache
and the fifteen-minute price files reproduce fct_virtual_awards_hourly.pnl_usd per bid within
1e-9. Every expectation is computed from the build's own files; nothing compares the two
builds with each other."""

import numpy as np
import pandas as pd
import pytest

from caiso_platform import schemas
from caiso_platform.io import read_parquet

pytestmark = pytest.mark.warehouse


def _fmm_hourly_mean(ctx) -> pd.Series:
    """Simple mean of the four fifteen-minute prices of each UTC hour; hours with fewer than
    four intervals have no price."""
    directory = schemas.raw_path("fmm_lmp", ctx.lake_raw_dir, ctx.node)
    frames = [pd.read_csv(p, usecols=["ts_utc", "lmp"]) for p in sorted(directory.glob("*.csv"))]
    fmm = pd.concat(frames, ignore_index=True)
    fmm["hour"] = pd.to_datetime(fmm["ts_utc"], utc=True).dt.floor("h")
    grouped = fmm.groupby("hour")["lmp"].agg(["count", "mean"])
    return grouped.loc[grouped["count"] == 4, "mean"]


def _settle(ctx) -> pd.DataFrame:
    bids = read_parquet("virtual_bids", ctx)
    lmp = pd.read_csv(ctx.data_dir / f"lmp_{ctx.node}.csv")
    da = pd.Series(lmp["lmp"].to_numpy(), index=pd.to_datetime(lmp["ts_utc"], utc=True))
    rt = _fmm_hourly_mean(ctx)
    bids["da"] = da.reindex(bids["ts_utc"]).to_numpy()
    bids["rt"] = rt.reindex(bids["ts_utc"]).to_numpy()
    limit = bids["limit_price_usd_mwh"]
    supply = (bids["side"] == "supply") & (limit.isna() | (bids["da"] > limit))
    demand = (bids["side"] == "demand") & (limit.isna() | (bids["da"] < limit))
    cleared = np.where(supply | demand, bids["bid_mw"], 0.0)
    position = np.where(bids["side"] == "supply", cleared, -cleared)
    pnl = position * (bids["da"] - bids["rt"])
    pnl = np.where(cleared == 0, 0.0, pnl)
    pnl = np.where(bids["da"].isna(), np.nan, pnl)
    bids["pnl_usd"] = pnl
    return bids.set_index(["strategy_id", "forecast_source", "ts_utc", "side"])["pnl_usd"]


@pytest.mark.parametrize("fixture", ["warehouse", "warehouse_steady"])
def test_hourly_award_pnl_matches_a_pandas_settlement(request, fixture):
    wh = request.getfixturevalue(fixture)
    reference = _settle(wh.ctx).sort_index()
    mart = wh.query(
        "select strategy_id, forecast_source, ts_utc, side, pnl_usd "
        "from marts.fct_virtual_awards_hourly"
    )
    mart["ts_utc"] = mart["ts_utc"].dt.tz_convert("UTC")
    mart = mart.set_index(["strategy_id", "forecast_source", "ts_utc", "side"])["pnl_usd"]
    mart = mart.sort_index()
    assert len(mart) == len(reference) > 100_000
    assert mart.index.equals(reference.index)
    both_null = mart.isna() & reference.isna()
    assert (mart.isna() == reference.isna()).all()
    np.testing.assert_allclose(
        mart[~both_null].to_numpy(float), reference[~both_null].to_numpy(float), atol=1e-9, rtol=0
    )
    assert (reference != 0).sum() > 1000


@pytest.mark.parametrize("fixture", ["warehouse", "warehouse_steady"])
def test_awards_pay_the_cleared_price_and_liquidate_at_the_fmm_mean(request, fixture):
    wh = request.getfixturevalue(fixture)
    legs = wh.query(
        "select l.leg, l.price_usd_mwh, a.da_lmp_usd_mwh, a.rt_fmm_lmp_usd_mwh, "
        "a.limit_price_usd_mwh, l.energy_mwh, a.position_mw "
        "from marts.fct_settlement_hourly l "
        "join marts.fct_virtual_awards_hourly a "
        "  on a.strategy_id = l.strategy_id and a.forecast_source = l.forecast_source "
        " and a.ts_utc = l.ts_utc and a.position_mw <> 0 "
        "where l.book = 'trading'"
    )
    award = legs[legs["leg"] == "award"]
    assert len(award) > 1000
    np.testing.assert_allclose(award["price_usd_mwh"], award["da_lmp_usd_mwh"], rtol=0, atol=0)
    np.testing.assert_allclose(award["energy_mwh"], award["position_mw"], rtol=0, atol=0)
    assert (award["price_usd_mwh"] != award["limit_price_usd_mwh"]).any()
    liquidation = legs[(legs["leg"] == "liquidation") & legs["price_usd_mwh"].notna()]
    np.testing.assert_allclose(
        liquidation["price_usd_mwh"], liquidation["rt_fmm_lmp_usd_mwh"], rtol=0, atol=0
    )
    np.testing.assert_allclose(
        liquidation["energy_mwh"], -liquidation["position_mw"], rtol=0, atol=0
    )
