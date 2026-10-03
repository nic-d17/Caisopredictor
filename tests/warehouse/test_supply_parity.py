"""Python-versus-SQL parity of the supply book: a pandas reference computed from the landed
generation Parquet and the day-ahead price cache must reproduce rpt_supply_resource_yearly,
the curtailment rule must hold hour by hour, and the daily PnL table must carry the supply
revenue. Every assertion is a property of one build and is computed from that build's own
files; nothing compares the two builds with each other."""

import numpy as np
import pandas as pd
import pytest

from caiso_platform.io import read_parquet
from caiso_platform.seeds import read_seed

pytestmark = pytest.mark.warehouse

MARKET_TZ = "America/Los_Angeles"


def _reference(ctx) -> pd.DataFrame:
    """Revenue, value factor and realized price per resource, supply strategy and Pacific
    year, from the Parquet generation, the LMP cache and the strategies seed."""
    gen = read_parquet("resource_generation", ctx)
    registry = read_parquet("resource_registry", ctx).set_index("resource_id")
    lmp = pd.read_csv(ctx.data_dir / f"lmp_{ctx.node}.csv")
    lmp["ts_utc"] = pd.to_datetime(lmp["ts_utc"], utc=True)
    priced = gen.merge(lmp[["ts_utc", "lmp"]], on="ts_utc", how="inner")
    priced["year"] = priced["ts_utc"].dt.tz_convert(MARKET_TZ).dt.year
    strategies = read_seed("strategies", ctx)
    rows = []
    for _, s in strategies[strategies["book"] == "supply"].iterrows():
        floor = s["offer_floor_usd_mwh"]
        p = priced.copy()
        deliver = pd.isna(floor) | (p["lmp"] >= floor)
        p["delivered"] = p["potential_mw"].where(deliver, 0.0)
        for (resource_id, year), g in p.groupby(["resource_id", "year"]):
            potential_mwh = g["potential_mw"].sum()
            revenue = (g["delivered"] * g["lmp"]).sum()
            flat = g["lmp"].mean()
            capture = (g["potential_mw"] * g["lmp"]).sum() / potential_mwh
            rows.append(
                {
                    "resource_id": resource_id,
                    "strategy_id": s["strategy_id"],
                    "year": int(year),
                    "n_hours": len(g),
                    "revenue_usd": revenue,
                    "value_factor": capture / flat,
                    "realized_price_usd_per_potential_mwh": revenue / potential_mwh,
                    "capacity_factor": potential_mwh / (registry.at[resource_id, "ac_mw"] * len(g)),
                }
            )
    return pd.DataFrame(rows).set_index(["resource_id", "strategy_id", "year"]).sort_index()


@pytest.mark.parametrize("fixture", ["warehouse", "warehouse_steady"])
def test_yearly_report_matches_the_pandas_reference(request, fixture):
    wh = request.getfixturevalue(fixture)
    reference = _reference(wh.ctx)
    assert len(reference) > 0
    report = (
        wh.query(
            "select resource_id, strategy_id, year, n_hours, revenue_usd, value_factor, "
            "realized_price_usd_per_potential_mwh, capacity_factor "
            "from marts.rpt_supply_resource_yearly"
        )
        .set_index(["resource_id", "strategy_id", "year"])
        .sort_index()
    )
    assert list(report.index) == list(reference.index)
    assert (report["n_hours"] == reference["n_hours"]).all()
    for col in (
        "revenue_usd",
        "value_factor",
        "realized_price_usd_per_potential_mwh",
        "capacity_factor",
    ):
        np.testing.assert_allclose(
            report[col].to_numpy(float),
            reference[col].to_numpy(float),
            rtol=1e-9,
            atol=0,
            err_msg=col,
        )


@pytest.mark.parametrize("fixture", ["warehouse", "warehouse_steady"])
def test_curtailing_strategy_never_delivers_into_a_negative_price(request, fixture):
    wh = request.getfixturevalue(fixture)
    bad = wh.query(
        "select count(*) as n from marts.fct_resource_generation_hourly "
        "where strategy_id = 'curtail_negative' and delivered_mw > 0 and da_lmp_usd_mwh < 0"
    )["n"].iloc[0]
    assert bad == 0
    delivered = wh.query(
        "select count(*) as n from marts.fct_resource_generation_hourly "
        "where strategy_id = 'curtail_negative' and delivered_mw > 0 and da_lmp_usd_mwh >= 0"
    )["n"].iloc[0]
    assert delivered > 0


@pytest.mark.parametrize("fixture", ["warehouse", "warehouse_steady"])
def test_daily_pnl_carries_the_supply_revenue(request, fixture):
    wh = request.getfixturevalue(fixture)
    daily = (
        wh.query(
            "select asset_id as resource_id, strategy_id, year(opr_date) as year, "
            "sum(net_pnl_usd) as pnl, count(*) filter (where not is_fully_settled) as unsettled "
            "from marts.fct_pnl_daily where book = 'supply' group by all"
        )
        .set_index(["resource_id", "strategy_id", "year"])
        .sort_index()
    )
    assert len(daily) > 0 and (daily["unsettled"] == 0).all()
    # A supply position-day is a Pacific day with a price in every hour; the first and last
    # days of the price cache are partial and are not position-days, so the daily table
    # carries the yearly revenue of the complete days.
    yearly = (
        wh.query(
            "with days as ("
            "  select g.resource_id, g.strategy_id, g.opr_date, sum(g.revenue_usd) as revenue_usd "
            "  from marts.fct_resource_generation_hourly g join marts.dim_date d using (opr_date) "
            "  group by all having count(*) = any_value(d.hours_in_day)) "
            "select resource_id, strategy_id, year(opr_date) as year, "
            "sum(revenue_usd) as revenue_usd from days group by all"
        )
        .set_index(["resource_id", "strategy_id", "year"])
        .sort_index()
    )
    assert list(daily.index) == list(yearly.index)
    np.testing.assert_allclose(
        daily["pnl"].to_numpy(float), yearly["revenue_usd"].to_numpy(float), rtol=1e-9, atol=0
    )
