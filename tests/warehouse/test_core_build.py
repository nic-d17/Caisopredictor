"""The core of the warehouse on real data: the hour dimension, the day-ahead prices, the unified
ledger's contract, the catalog metadata every mart must carry, zone independence of every view,
the completeness test's negative controls, and the morning-state build.

Every assertion here is a property of one build. Nothing compares the two builds with each
other: the morning state is a snapshot production rewrites every day, so "one day fewer than the
committed build" is true on one commit and false on the next."""

import dataclasses
import json
import os

import pandas as pd
import pytest
from core_steady import newest_issue_day

pytestmark = pytest.mark.warehouse

PNL_DAILY_COLUMNS = [
    "pnl_daily_id", "opr_date", "book", "strategy_id", "asset_id", "forecast_source", "node",
    "strategy_role", "is_book_of_record", "n_hours", "n_lines", "n_unsettled_lines",
    "is_fully_settled", "has_provisional_price", "settlement_status", "energy_sold_mwh",
    "energy_bought_mwh", "da_energy_usd", "rt_energy_usd", "market_revenue_usd",
    "degradation_usd", "net_pnl_usd", "is_simulated",
]  # fmt: skip


def test_hour_dimension_covers_five_years_with_dst_days(warehouse):
    assert warehouse.query("select count(*) as n from marts.dim_hour")["n"].iloc[0] == 43824
    days = warehouse.query(
        "select opr_date, hours_in_day from marts.dim_date "
        "where opr_date in (date '2025-11-02', date '2026-03-08') order by opr_date"
    )
    assert list(days["hours_in_day"]) == [25, 23]


def test_dam_prices_match_the_committed_cache_row_for_row(warehouse):
    ctx = warehouse.ctx
    cache = pd.read_csv(ctx.data_dir / f"lmp_{ctx.node}.csv")
    mart = warehouse.query(
        "select count(*) as n, sum(lmp_usd_mwh) as s from marts.fct_dam_prices_hourly"
    )
    assert mart["n"].iloc[0] == len(cache)
    assert mart["s"].iloc[0] == pytest.approx(cache["lmp"].sum(), rel=1e-12)


def test_daily_pnl_table_carries_the_contract_columns(warehouse):
    """The unified ledger builds before any book exists; what matters is that the daily table
    keeps the column list every consumer reads."""
    described = warehouse.query("describe marts.fct_pnl_daily")
    assert described["column_name"].tolist() == PNL_DAILY_COLUMNS


def test_window_days_cover_every_window_exactly(warehouse):
    rows = warehouse.query(
        "select window_id, count(*) as n, any_value(n_days_in_window) as expected, "
        "any_value(is_full_calendar_year) as full_year "
        "from marts.dim_window_day group by 1 order by 1"
    )
    assert (rows["n"] == rows["expected"]).all()
    assert set(rows[rows["full_year"]]["window_id"]) == {"cy2024", "cy2025"}


def test_every_mart_carries_a_description_a_grain_and_a_key(warehouse):
    """Checked here, at build time, so a mart cannot land without the metadata the generated
    catalog renders."""
    manifest = json.loads((warehouse.ctx.warehouse_dir / "target" / "manifest.json").read_text())
    nodes = manifest["nodes"]
    keyed = set()
    for node in nodes.values():
        if node["resource_type"] == "test":
            meta = node.get("test_metadata") or {}
            if meta.get("name") in ("unique", "unique_combination_of_columns"):
                keyed.update(node["depends_on"]["nodes"])
    problems = []
    for uid, node in nodes.items():
        if node["resource_type"] != "model" or node["fqn"][1] != "marts":
            continue
        has_pk = any(c.get("type") == "primary_key" for c in node.get("constraints", []))
        if not node.get("description"):
            problems.append(f"{node['name']}: no description")
        if not (node.get("config", {}).get("meta") or {}).get("grain"):
            problems.append(f"{node['name']}: no meta.grain")
        if not (has_pk or uid in keyed):
            problems.append(f"{node['name']}: no primary key constraint or unique test")
    assert problems == []


def _views(warehouse):
    """Every model materialised as a view, as `schema.name`, from the build's manifest."""
    manifest = json.loads((warehouse.ctx.warehouse_dir / "target" / "manifest.json").read_text())
    return sorted(
        f"{node['schema']}.{node['name']}"
        for node in manifest["nodes"].values()
        if node["resource_type"] == "model" and node["config"].get("materialized") == "view"
    )


def _instants_in_utc(frame):
    """The DuckDB client returns TIMESTAMPTZ columns in the session zone; compare instants."""
    for col in frame.columns:
        if isinstance(frame[col].dtype, pd.DatetimeTZDtype):
            frame[col] = frame[col].dt.tz_convert("UTC")
    return frame


@pytest.mark.parametrize("fixture", ["warehouse", "warehouse_steady"])
def test_every_view_returns_the_same_rows_under_a_pacific_session(request, fixture):
    """Marts are tables built under the UTC profile, so published numbers cannot depend on the
    session zone; views are evaluated by whoever opens the file, so each one is queried under
    UTC and under America/Los_Angeles and must return the same instants, dates and values."""
    wh = request.getfixturevalue(fixture)
    views = _views(wh)
    assert views, "the manifest lists no view"
    for view in views:
        sql = f"select * from {view} order by all"
        utc = _instants_in_utc(wh.query(sql))
        pacific = _instants_in_utc(wh.query(sql, time_zone="America/Los_Angeles"))
        pd.testing.assert_frame_equal(utc, pacific, obj=view)


def _dbt_build_on_a_trimmed_price_cache(warehouse, tmp_path, drop):
    """Build +fct_dam_prices_hourly on a copy of the data directory whose LMP cache lacks the
    rows `drop` selects; returns the status of the completeness test from run_results.json."""
    from caiso_platform import build

    ctx = warehouse.ctx
    data = tmp_path / "data"
    data.mkdir()
    for src in ctx.data_dir.iterdir():
        if src.name == f"lmp_{ctx.node}.csv":
            lmp = pd.read_csv(src, dtype=str)
            lmp[~drop(pd.to_datetime(lmp["ts_utc"], utc=True))].to_csv(data / src.name, index=False)
        else:
            os.symlink(src, data / src.name)
    trimmed = dataclasses.replace(
        ctx, data_dir=data, derived_dir=tmp_path / "derived", duckdb_path=tmp_path / "x.duckdb"
    )
    target = tmp_path / "target"
    rc = build.dbt_build(
        trimmed,
        select=["+fct_dam_prices_hourly", "+dim_date"],
        extra_args=["--indirect-selection", "cautious", "--target-path", str(target)],
    )
    results = json.loads((target / "run_results.json").read_text())["results"]
    status = {
        r["unique_id"].rsplit(".", 1)[0]: r["status"]
        for r in results
        if "complete_operating_days" in r["unique_id"]
    }
    assert status, "the completeness test did not run"
    return rc, set(status.values())


def test_completeness_test_catches_a_missing_hour(warehouse, tmp_path):
    cut = pd.Timestamp("2025-06-15 20:00", tz="UTC")
    rc, statuses = _dbt_build_on_a_trimmed_price_cache(warehouse, tmp_path, lambda ts: ts == cut)
    assert rc != 0 and statuses == {"fail"}


def test_completeness_test_catches_a_whole_missing_day(warehouse, tmp_path):
    """A day with no rows never enters a row count; the test is driven from the calendar so
    that an absent day fails like a short one."""
    pacific = pd.Timestamp("2025-06-15", tz="America/Los_Angeles")
    start, end = pacific.tz_convert("UTC"), (pacific + pd.Timedelta(days=1)).tz_convert("UTC")
    rc, statuses = _dbt_build_on_a_trimmed_price_cache(
        warehouse, tmp_path, lambda ts: (ts >= start) & (ts < end)
    )
    assert rc != 0 and statuses == {"fail"}


def test_morning_state_builds_with_a_pending_forecast_day(warehouse_steady):
    ctx = warehouse_steady.ctx
    d = newest_issue_day(ctx.forecasts_dir, ctx.node)
    last_price_day = warehouse_steady.query(
        "select max(opr_date) as d from marts.fct_dam_prices_hourly"
    )["d"].iloc[0]
    assert pd.Timestamp(last_price_day).date() < d
    assert (ctx.forecasts_dir / f"dam_{ctx.node}_{d}.csv").exists()
