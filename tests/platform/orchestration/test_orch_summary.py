"""The summary writer on a hand-made warehouse (data-through, the last operating dates of the
book-of-record strategies, the warnings) and the merge of ingest and check rows."""

import dataclasses
import json
from datetime import date, timedelta

import duckdb

from caiso_platform.ingest import registry
from caiso_platform.orchestration import summary

ALL = list(registry.SOURCES)


def _warehouse(path):
    con = duckdb.connect(str(path))
    con.execute("create schema marts")
    con.execute(
        "create table marts.fct_prices_hourly (node varchar, ts_utc timestamptz, "
        "da_lmp_usd_mwh double, rt_fmm_lmp_usd_mwh double, rt_price_status varchar)"
    )
    con.execute(
        "insert into marts.fct_prices_hourly values "
        "('N', '2026-09-01 00:00:00+00', 30.0, 28.0, 'final'), "
        "('N', '2026-09-01 01:00:00+00', 31.0, 29.0, 'provisional'), "
        "('N', '2026-09-01 02:00:00+00', 32.0, null, 'missing')"
    )
    con.execute(
        "create table marts.fct_fmm_prices_15min (node varchar, interval_start_utc timestamptz, "
        "price_status varchar)"
    )
    con.execute(
        "insert into marts.fct_fmm_prices_15min values "
        "('N', '2026-09-01 00:00:00+00', 'final'), ('N', '2026-09-01 00:15:00+00', 'final'), "
        "('N', '2026-09-02 05:45:00+00', 'provisional')"
    )
    con.execute(
        "create table marts.fct_pnl_daily (opr_date date, book varchar, strategy_id varchar, "
        "asset_id varchar, forecast_source varchar, is_book_of_record boolean, "
        "settlement_status varchar, n_unsettled_lines integer, market_revenue_usd double, "
        "degradation_usd double, net_pnl_usd double)"
    )
    rows = []
    for i in range(16):
        day = date(2026, 8, 1) + timedelta(days=i)
        status = "pending" if i == 15 else "provisional" if i >= 10 else "settled"
        net = None if status == "pending" else 10.0 + i
        rows.append(
            (day, "trading", "band_fade_k100", "virtual", "live", True, status, 0, net, 0.0, net)
        )
        rows.append(
            (day, "trading", "band_fade_k050", "virtual", "live", False, status, 0, net, 0.0, net)
        )
    con.executemany("insert into marts.fct_pnl_daily values (?,?,?,?,?,?,?,?,?,?,?)", rows)
    con.close()


def test_markdown_reports_data_through_the_last_14_book_of_record_dates_and_warnings(
    tmp_ctx, tmp_path
):
    ctx = dataclasses.replace(tmp_ctx, duckdb_path=tmp_path / "w.duckdb")
    _warehouse(ctx.duckdb_path)
    text = summary.pnl_summary_markdown(
        ctx,
        ingest_rows=[{"source": "fmm_lmp", "problems": ["warn: stale: 40 h old"]}],
        check_rows=[summary.check_row("gas", ["3 missing hourly stamp(s)"])],
        warnings=["optional source(s) failed: ['resource_wx_wind']"],
    )
    assert "(`fct_prices_hourly.da_lmp_usd_mwh`) | 2026-09-01 02:00 UTC | | | |" in text
    assert "(`rt_fmm_lmp_usd_mwh`) | 2026-09-01 01:00 UTC | 1 | 1 | 1 |" in text
    assert "(`fct_fmm_prices_15min`) | 2026-09-02 05:45 UTC | 2 | 1 | |" in text
    assert text.count("band_fade_k100") == 14 and "band_fade_k050" not in text
    assert "| 2026-08-16 | trading | band_fade_k100 | virtual | live | pending | 0 | null |" in text
    assert "| 2026-08-02 |" not in text  # the fifteenth date back
    assert "| settled | 0 | 19.00 | 0.00 | 19.00 |" in text
    assert "- optional source(s) failed: ['resource_wx_wind']" in text
    assert "- fmm_lmp: warn: stale: 40 h old" in text
    assert "- check gas: 3 missing hourly stamp(s)" in text
    # The connection is closed: the file can be opened for writing right away.
    duckdb.connect(str(ctx.duckdb_path)).close()


def test_markdown_without_a_warehouse_says_so(tmp_ctx):
    text = summary.pnl_summary_markdown(tmp_ctx)
    assert "No price mart to read." in text and "No book-of-record rows" in text
    assert "warn: warehouse not built" in text


def test_write_ingest_summary_holds_one_object_per_registered_source(tmp_ctx):
    ingest_rows = [
        {"source": "fmm_lmp", "mode": "refetch", "requests": 1, "problems": [], "ok": True}
    ]
    check_rows = [summary.check_row(n, ["warn: stale"] if n == "fmm_lmp" else []) for n in ALL[:5]]
    path = summary.write_ingest_summary(ingest_rows, check_rows, tmp_ctx)
    body = json.loads(path.read_text())
    assert [s["source"] for s in body["sources"]] == ALL
    first = body["sources"][0]
    assert first["requests"] == 1 and first["check_problems"] == ["warn: stale"] and first["ok"]
    assert body["sources"][4]["problems"] == [] and body["sources"][4]["ok"] is True
    assert body["sources"][5]["ok"] is None  # neither ingested nor checked
    assert summary.check_row("fmm_lmp", ["day x has 95 intervals"])["ok"] is False
    assert summary.failure_row("fmm_lmp", "TimedOut: 1800 s")["ok"] is False
