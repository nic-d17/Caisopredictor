"""The newest issued forecast is a position before it is a settled day. On every build the
newest position-eligible issue day has live dispatch and live bids whose daily rows are pending
until every hour of the day has its prices and settled once it has; on the morning-state build
it is pending by construction. The summaries never include that day (every window ends before
it), and no error-severity test fails in either build. Every assertion is a property of the
build it runs on; nothing compares the two builds with each other."""

import json

import pandas as pd
import pytest
from core_steady import newest_issue_day

from caiso_platform.timeutil import pt_day_hours_utc

pytestmark = pytest.mark.warehouse


def _newest(wh):
    ctx = wh.ctx
    d = newest_issue_day(ctx.forecasts_dir, ctx.node)
    issue = wh.query(
        "select is_position_eligible from intermediate.int_forecasts__issues "
        f"where node = '{ctx.node}' and target_date = date '{d}' and not is_reissue_file"
    )
    assert len(issue) == 1
    priced = wh.query(
        "select count(*) as n from marts.fct_dam_prices_hourly "
        f"where node = '{ctx.node}' and opr_date = date '{d}'"
    )["n"].iloc[0]
    return d, bool(issue["is_position_eligible"].iloc[0]), int(priced)


def _live_rows(wh, d):
    return wh.query(
        "select book, strategy_id, n_hours, n_lines, settlement_status, is_fully_settled, "
        "net_pnl_usd, market_revenue_usd, da_energy_usd, rt_energy_usd, degradation_usd "
        "from marts.fct_pnl_daily "
        f"where forecast_source = 'live' and opr_date = date '{d}' order by book, strategy_id"
    )


@pytest.mark.parametrize("fixture", ["warehouse", "warehouse_steady"])
def test_newest_issue_day_is_pending_until_priced_and_settled_once_priced(request, fixture):
    wh = request.getfixturevalue(fixture)
    d, eligible, priced = _newest(wh)
    hours = len(pt_day_hours_utc(d))
    rows = _live_rows(wh, d)
    dollars = [
        "net_pnl_usd",
        "market_revenue_usd",
        "da_energy_usd",
        "rt_energy_usd",
        "degradation_usd",
    ]
    if not eligible:
        assert rows.empty
        return
    assert set(zip(rows["book"], rows["strategy_id"], strict=True)) >= {
        ("storage", "model_p50"),
        ("trading", "band_fade_k100"),
    }
    storage = rows[rows["book"] == "storage"].iloc[0]
    assert storage["n_hours"] == hours
    if priced < hours:
        assert (rows["settlement_status"] == "pending").all()
        assert not rows["is_fully_settled"].any()
        assert rows[dollars].isna().all(axis=None)
        # The storage schedule exists and carries unpriced lines; the bids cannot clear yet.
        assert storage["n_lines"] > 0
        assert (rows.loc[rows["book"] == "trading", "n_lines"] == 0).all()
    else:
        assert rows["is_fully_settled"].all()
        assert (rows["settlement_status"] != "pending").all()
        assert rows[dollars].notna().all(axis=None)


def test_morning_state_leaves_the_newest_issue_day_unpriced(warehouse_steady):
    d, eligible, priced = _newest(warehouse_steady)
    assert priced == 0
    if eligible:
        live = f"forecast_source = 'live' and opr_date = date '{d}'"
        dispatch = warehouse_steady.query(
            "select count(*) as n, count(da_lmp_usd_mwh) as priced "
            f"from marts.fct_storage_dispatch_hourly where {live} and strategy_id = 'model_p50'"
        )
        assert dispatch["n"].iloc[0] == len(pt_day_hours_utc(d))
        assert dispatch["priced"].iloc[0] == 0
        bids = warehouse_steady.query(
            "select count(*) as n, count(*) filter (where clearing_status = 'pending') as pending "
            f"from marts.fct_virtual_awards_hourly where {live} and strategy_id = 'band_fade_k100'"
        )
        assert bids["n"].iloc[0] > 0 and bids["n"].iloc[0] == bids["pending"].iloc[0]


@pytest.mark.parametrize("fixture", ["warehouse", "warehouse_steady"])
def test_summaries_end_before_the_newest_issue_day(request, fixture):
    wh = request.getfixturevalue(fixture)
    d, _, _ = _newest(wh)
    for table in ("rpt_trading_strategy_summary", "rpt_storage_strategy_summary"):
        last = wh.query(f"select max(last_settled_date) as d, count(*) as n from marts.{table}")
        assert last["n"].iloc[0] > 0
        assert pd.Timestamp(last["d"].iloc[0]).date() < d
    windows = wh.query("select max(end_date) as d from marts.dim_window_day")
    assert pd.Timestamp(windows["d"].iloc[0]).date() < d


@pytest.mark.parametrize("fixture", ["warehouse", "warehouse_steady"])
def test_no_error_severity_test_failed(request, fixture):
    wh = request.getfixturevalue(fixture)
    results = json.loads((wh.ctx.derived_dir / "run_results_build.json").read_text())["results"]
    bad = [r["unique_id"] for r in results if r["status"] in ("error", "fail")]
    assert bad == []
    ran = [r["unique_id"] for r in results if ".pnl__" in r["unique_id"]]
    assert len(ran) >= 20
