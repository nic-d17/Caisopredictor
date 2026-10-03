"""The report command without a warehouse build: rounding per unit, the two renderers, the
README block, the comparison behind --check, and a write-then-check round trip plus the
dashboard export on a small synthetic warehouse."""

import ast
import dataclasses
import json
from pathlib import Path

import pytest

from caiso_platform import report
from caiso_platform.paths import REPO_ROOT, default_context

# ---------------------------------------------------------------------------------------------
# Rounding and formatting: one rule per unit


@pytest.mark.parametrize(
    ("value", "unit", "rounded", "text"),
    [
        (6.104104, "usd_per_mwh", 6.1, "6.10 $/MWh"),
        (-3.758096, "usd_per_mwh", -3.76, "-3.76 $/MWh"),
        (1234.56, "usd", 1235.0, "$1,235"),
        (-1234.56, "usd", -1235.0, "-$1,235"),
        (49093.709922, "usd_per_mw_year", 49094.0, "49,094 $/MW-yr"),
        (1.2345, "usd_per_kw_year", 1.23, "1.23 $/kW-yr"),
        (12.345, "usd_per_mw_day", 12.35, "12.35 $/MW-day"),  # the half rounds away under repr
        (0.713542, "ratio", 0.714, "0.714"),
        (16.0, "days", 16.0, "16 days"),
        (384.0, "hours", 384.0, "384 hours"),
        (2.3456, "tstat", 2.35, "t = 2.35"),
        (141.0, "count", 141.0, "141"),
        (33.04, "seconds", 33.0, "33 s"),
        (-0.001, "usd_per_mwh", 0.0, "0.00 $/MWh"),
    ],
)
def test_one_rounding_rule_per_unit(value, unit, rounded, text):
    assert report.round_value(value, unit) == rounded
    assert report.format_value(value, unit) == text


def test_every_accepted_unit_has_a_rounding_rule_and_a_tolerance():
    assert set(report.UNITS) == {
        "usd_per_mwh", "usd", "usd_per_mw_day", "usd_per_kw_year", "usd_per_mw_year", "ratio",
        "days", "hours", "tstat", "count", "seconds",
    }  # fmt: skip
    for unit in report.UNITS:
        if unit == "seconds":
            with pytest.raises(ValueError):  # build time is rendered, never compared
                report.tolerance(1.0, unit)
        else:
            assert report.tolerance(100.0, unit) >= 0
    assert report.format_value(None, "usd") == ""


# ---------------------------------------------------------------------------------------------
# The comparison behind --check


def _metric(metric_id, value, unit, **extra):
    row = {
        "metric_id": metric_id,
        "section": metric_id.split(".")[0],
        "label": "x",
        "value": value,
        "unit": unit,
        "window_id": None,
        "n_days": None,
        "n_days_in_window": None,
        "n_days_provisional": 0,
        "first_date": None,
        "last_date": None,
        "baseline_label": None,
        "baseline_value": None,
        "caveat": "c",
        "source_model": "m",
        "is_headline": False,
        "display_order": None,
    }
    row.update(extra)
    return row


def test_compare_metrics_is_quiet_when_rows_agree_within_their_tolerances():
    expected = [
        _metric("forecast.a.mae", 6.104, "usd_per_mwh", baseline_label="b", baseline_value=6.92),
        _metric("forecast.a.days", 16.0, "days"),
        _metric("storage.a.value", 100_000.0, "usd"),
        _metric("supply.a.rev", 49_094.0, "usd_per_mw_year"),
    ]
    actual = [
        _metric("forecast.a.mae", 6.11, "usd_per_mwh", baseline_label="b", baseline_value=6.925),
        _metric("forecast.a.days", 16.0, "days"),
        _metric("storage.a.value", 100_024.0, "usd"),  # the $25 floor: 1e-4 x 100,000 is only 10
        _metric("supply.a.rev", 49_118.0, "usd_per_mw_year"),  # under the $25 floor
    ]
    assert report.compare_metrics(expected, actual) == []


def test_compare_metrics_flags_changed_values_beyond_tolerance():
    expected = [
        _metric("forecast.a.mae", 6.104, "usd_per_mwh"),
        _metric("forecast.a.days", 16.0, "days"),
        _metric("storage.a.value", 1_000_000.0, "usd"),
        _metric("supply.a.rev", 1_000.0, "usd_per_mw_year"),
        _metric("forecast.a.cov", 0.75, "ratio", baseline_label="b", baseline_value=0.70),
    ]
    actual = [
        _metric("forecast.a.mae", 6.12, "usd_per_mwh"),  # 0.016 > 0.01
        _metric("forecast.a.days", 17.0, "days"),  # exact
        _metric("storage.a.value", 1_000_101.0, "usd"),  # 101 > 1e-4 x 1,000,000
        _metric("supply.a.rev", 1_026.0, "usd_per_mw_year"),  # 26 > the $25 floor
        _metric("forecast.a.cov", 0.75, "ratio", baseline_label="b", baseline_value=0.72),
    ]
    problems = report.compare_metrics(expected, actual)
    assert [p.split(":")[0] for p in problems] == [
        "forecast.a.cov",
        "forecast.a.days",
        "forecast.a.mae",
        "storage.a.value",
        "supply.a.rev",
    ]
    assert "baseline_value" in problems[0] and "tolerance 0.01" in problems[0]
    assert "tolerance 100 usd" in problems[3]
    assert "tolerance 25 usd_per_mw_year" in problems[4]


def test_compare_metrics_flags_missing_and_extra_ids_and_changed_labels():
    expected = [
        _metric("forecast.a.mae", 6.1, "usd_per_mwh"),
        _metric("forecast.b.mae", 1.0, "usd_per_mwh"),
    ]
    actual = [
        _metric("forecast.a.mae", 6.1, "usd_per_mwh", window_id="w", caveat="other"),
        _metric("forecast.c.mae", 2.0, "usd_per_mwh"),
    ]
    problems = report.compare_metrics(expected, actual)
    assert problems == [
        "forecast.b.mae: in results.json but not in the warehouse",
        "forecast.c.mae: in the warehouse but not in results.json",
        "forecast.a.mae: window_id None -> 'w'",
        "forecast.a.mae: caveat 'c' -> 'other'",
    ]


def test_compare_metrics_treats_a_lost_baseline_as_a_difference():
    expected = [_metric("f.a.mae", 1.0, "usd_per_mwh", baseline_label="b", baseline_value=2.0)]
    actual = [_metric("f.a.mae", 1.0, "usd_per_mwh", baseline_label="b", baseline_value=None)]
    assert report.compare_metrics(expected, actual) == ["f.a.mae: baseline_value 2.0 -> None"]


def _window(window_id, **extra):
    row = {
        "window_id": window_id,
        "basis": "replay",
        "start_date": "2026-07-13",
        "end_date": "2026-08-24",
        "description": "d",
    }
    row.update(extra)
    return row


def test_compare_windows_flags_a_moved_reworded_missing_or_extra_window():
    expected = [_window("a"), _window("b"), _window("c")]
    actual = [_window("a", end_date="2026-12-31", description="stale"), _window("b"), _window("d")]
    assert report.compare_windows(expected, actual) == [
        "windows block, c: in results.json but not in the warehouse",
        "windows block, d: in the warehouse but not in results.json",
        "windows block, a: end_date '2026-08-24' -> '2026-12-31'",
        "windows block, a: description 'd' -> 'stale'",
    ]
    assert report.compare_windows(expected, expected) == []
    assert report.compare_windows(expected, expected[::-1]) == [
        "windows block: the same windows in a different order"
    ]
    assert report.compare_windows([], []) == []


# ---------------------------------------------------------------------------------------------
# Rendering


def _results():
    return {
        "generated": {
            "data_commit": "abc123",
            "built_at_utc": "2026-10-02T12:00:00+00:00",
            "build_seconds": 33.4,
            "data_through": {
                "dam_lmp": "2026-08-28 23:00 UTC",
                "fmm_lmp": "2026-10-03 01:15 UTC",
                "live_forecast": "2026-08-27",
                "replay": "2026-08-25",
            },
        },
        "platform": {"models": 42, "dbt_tests": 298, "sources": 16, "seeds": 8},
        "windows": [
            {
                "window_id": "cy2025",
                "basis": "history",
                "start_date": "2025-01-01",
                "end_date": "2025-12-31",
                "description": "Full calendar year",
            },
            {
                "window_id": "live_2026q3",
                "basis": "live",
                "start_date": "2026-07-07",
                "end_date": "2026-08-26",
                "description": "Issued before the deadline; long gaps",
            },
        ],
        "metrics": [
            _metric(
                "forecast.live.k1.live_2026q3.mae",
                6.104104,
                "usd_per_mwh",
                label="MAE of the P50",
                window_id="live_2026q3",
                n_days=16,
                n_days_in_window=51,
                first_date="2026-07-07",
                last_date="2026-08-26",
                baseline_label="yesterday's price",
                baseline_value=6.922728,
                caveat="Sixteen days.",
                source_model="rpt_forecast_skill",
                is_headline=True,
                display_order=300,
            ),
            _metric(
                "supply.solar_x.curtail_negative.2025.capacity_factor",
                0.335409,
                "ratio",
                label="Capacity factor",
                window_id="cy2025",
                n_days=365,
                n_days_in_window=365,
                first_date="2025-01-01",
                last_date="2025-12-31",
                caveat="On potential output.",
                source_model="rpt_supply_resource_yearly",
                is_headline=True,
                display_order=200,
            ),
            _metric(
                "prices.cy2024.tb4_spread",
                53.44042,
                "usd_per_mwh",
                label="Mean daily TB4 spread",
                window_id="cy2024",
                n_days=366,
                n_days_in_window=366,
                first_date="2024-01-01",
                last_date="2024-12-31",
                caveat="Complete days.",
                source_model="fct_dam_prices_daily",
            ),
        ],
    }


EXPECTED_TABLES = "\n".join(
    [
        "## Windows",
        "",
        "| window | basis | from | to | meaning |",
        "|---|---|---|---|---|",
        "| cy2025 | history | 2025-01-01 | 2025-12-31 | Full calendar year |",
        "| live_2026q3 | live | 2026-07-07 | 2026-08-26 | Issued before the deadline; long gaps |",
        "",
        "## Supply",
        "",
        "| metric | what | value | baseline | window | days | caveat |",
        "|---|---|---|---|---|---|---|",
        "| `supply.solar_x.curtail_negative.2025.capacity_factor` | Capacity factor, solar_x "
        "curtail_negative 2025 | 0.335 |  | cy2025 | 365 | On potential output. |",
        "",
        "## Forecast skill",
        "",
        "| metric | what | value | baseline | window | days | caveat |",
        "|---|---|---|---|---|---|---|",
        "| `forecast.live.k1.live_2026q3.mae` | MAE of the P50, live k1 | 6.10 $/MWh "
        "| yesterday's price: 6.92 $/MWh | live_2026q3 | 16 of 51 (2026-07-07 to 2026-08-26) "
        "| Sixteen days. |",
        "",
        "## Prices",
        "",
        "| metric | what | value | baseline | window | days | caveat |",
        "|---|---|---|---|---|---|---|",
        "| `prices.cy2024.tb4_spread` | Mean daily TB4 spread | 53.44 $/MWh |  | cy2024 | 366 "
        "| Complete days. |",
        "",
    ]
)


def test_results_page_renders_one_table_per_section_with_window_days_baseline_and_caveat():
    page = report.render_results_md(_results())
    assert page.startswith("# Results\n")
    assert page.endswith(EXPECTED_TABLES)
    assert (
        "Platform: 42 models, 298 dbt data tests, 16 sources, 8 seeds; a clean clone builds in "
        "33 s; data through day-ahead prices 2026-08-28 23:00 UTC, fifteen-minute prices "
        "2026-10-03 01:15 UTC, live forecasts 2026-08-27, replay 2026-08-25 (data commit `abc123`)."
    ) in page


def test_span_is_shown_only_when_settled_days_cover_less_than_98_percent_of_the_window():
    m = _metric(
        "f.a.days", 1.0, "days", n_days=139, n_days_in_window=141, first_date="a", last_date="b"
    )
    assert report._days_cell(m) == "139 of 141"  # 98.6%: count only
    m["n_days"] = 138
    assert report._days_cell(m) == "138 of 141 (a to b)"  # 97.9%: the real span
    m["n_days"] = 141
    assert report._days_cell(m) == "141"
    assert report._days_cell(_metric("s.a.cf", 1.0, "ratio")) == ""


def test_readme_block_lists_headline_rows_in_display_order_then_the_platform_facts():
    block = report.render_readme_block(_results())
    lines = block.splitlines()
    assert lines[0] == report.RESULTS_START and lines[-1] == report.RESULTS_END
    rows = [line for line in lines if line.startswith("| ") and not line.startswith("| what")]
    assert rows == [
        "| Capacity factor, solar_x curtail_negative 2025 | 0.335 |  | cy2025 | 365 |",
        "| MAE of the P50, live k1 | 6.10 $/MWh | yesterday's price: 6.92 $/MWh | live_2026q3 "
        "| 16 of 51 (2026-07-07 to 2026-08-26) |",
    ]
    assert lines[-2].startswith("Platform: 42 models, 298 dbt data tests")
    assert len(lines) <= 30


def test_readme_block_is_idempotent_and_a_readme_without_markers_is_left_alone():
    block = report.render_readme_block(_results())
    text = f"# Title\n\nintro\n\n{report.RESULTS_START}\nold\n{report.RESULTS_END}\n\ntail\n"
    once = report.splice_readme(text, block)
    assert once == f"# Title\n\nintro\n\n{block}\n\ntail\n"
    assert report.splice_readme(once, block) == once
    assert report.splice_readme("# Title\n\nno markers here\n", block) is None


# ---------------------------------------------------------------------------------------------
# Write, check and the dashboard export on a synthetic warehouse

NODE = "TH_SP15_GEN-APND"

TINY_WAREHOUSE = """
create schema marts; create schema seeds;
create table marts.rpt_published_metrics (
    metric_id varchar, section varchar, label varchar, value double, unit varchar,
    window_id varchar, n_days integer, n_days_in_window integer, n_days_provisional integer,
    first_date date, last_date date, baseline_label varchar, baseline_value double,
    caveat varchar, source_model varchar, is_headline boolean, display_order integer);
insert into marts.rpt_published_metrics values
    ('forecast.live.k1.w.mae', 'forecast', 'MAE', 6.1, 'usd_per_mwh', 'w', 2, 2, 0,
     date '2026-08-01', date '2026-08-02', 'naive', 7.2, 'c', 'rpt_forecast_skill', true, 300),
    ('supply.r.s.2025.cf', 'supply', 'CF', 0.33, 'ratio', 'cy2025', 365, 365, 0,
     date '2025-01-01', date '2025-12-31', null, null, 'c', 'rpt_supply_resource_yearly',
     false, null);
create table seeds.evaluation_windows as
select * from (values
    ('w', 'live', date '2026-08-01', date '2026-08-02', 'two days'),
    ('cy2025', 'history', date '2025-01-01', date '2025-12-31', 'a year'),
    ('unused', 'history', date '2024-01-01', date '2024-12-31', 'quoted by no metric'))
    v(window_id, basis, start_date, end_date, description);
create table marts.fct_fmm_prices_15min as
select timestamptz '2026-08-03 01:15:00+00' as interval_start_utc;
create table hours as
select ts_utc, opr_date,
       cast(row_number() over (partition by opr_date order by ts_utc) as integer) as hour_seq
from (
    select ts_utc, cast(ts_utc at time zone 'America/Los_Angeles' as date) as opr_date
    from (select unnest(generate_series(timestamptz '2026-07-30 07:00:00+00',
                                        timestamptz '2026-08-03 06:00:00+00',
                                        interval 1 hour)) as ts_utc)
);
create table marts.fct_dam_prices_hourly as
select '{node}' as node, ts_utc, opr_date, hour_seq, hour_seq as he_pt,
       20.0 + hour_seq as lmp_usd_mwh
from hours;
create table marts.fct_forecast_hourly as
select 'live' as forecast_source, 1 as horizon_days, '{node}' as node, ts_utc, opr_date,
       hour_seq, hour_seq as he_pt,
       15.0 + hour_seq as p10, 21.0 + hour_seq as p50, 30.0 + hour_seq as p90,
       timestamptz '2026-08-02 16:30:00+00' as issued_at_utc, 'fcst@test' as model_gen
from hours where opr_date >= date '2026-08-01'
union all
select 'replay', 1, '{node}', ts_utc, opr_date, hour_seq, hour_seq,
       15.0 + hour_seq, 22.0 + hour_seq, 30.0 + hour_seq, null, null
from hours where opr_date between date '2026-07-30' and date '2026-08-02';
create table marts.fct_forecast_error_hourly as
select f.forecast_source, f.horizon_days, f.node, f.ts_utc, f.opr_date, f.hour_seq, f.he_pt,
       f.p10, f.p50, f.p90,
       p.lmp_usd_mwh as actual_usd_mwh, abs(f.p50 - p.lmp_usd_mwh) as abs_error_usd_mwh,
       p.lmp_usd_mwh between f.p10 and f.p90 as in_band,
       p.lmp_usd_mwh - 1 as naive_recent_usd_mwh,
       f.opr_date = date '2026-07-30' as in_sample, true as is_complete_day
from marts.fct_forecast_hourly f join marts.fct_dam_prices_hourly p using (node, ts_utc);
create table marts.fct_forecast_error_daily as
select forecast_source, horizon_days, node, opr_date from marts.fct_forecast_error_hourly
group by all having count(*) = 24;
create table marts.rpt_forecast_skill (
    forecast_source varchar, horizon_days integer, window_id varchar, node varchar,
    n_days integer, first_date date, last_date date, mae_usd_mwh double,
    mae_naive_recent_usd_mwh double, coverage_p10_p90 double);
insert into marts.rpt_forecast_skill values
    ('replay', 1, 'oos_all', '{node}', 3, date '2026-07-31', date '2026-08-02', 2.0, 1.0, 1.0),
    ('live', 1, 'w', '{node}', 2, date '2026-08-01', date '2026-08-02', 1.0, 1.0, 1.0);
create table marts.fct_market_fundamentals_hourly as
select ts_utc, 30000.0 as load_forecast_mw, 5000.0 as solar_forecast_mw,
       1000.0 as wind_forecast_mw, 24000.0 as net_load_forecast_mw, 3.0 as gas_index,
       2000.0 as outage_mw
from hours;
create table marts.fct_weather_forecast_hourly as
select ts_utc, site, 1 as lead_days, 25.0 as temperature_c
from hours, (values ('los_angeles'), ('fresno')) s(site);
"""


@pytest.fixture
def tiny_ctx(tmp_path):
    """A context whose DuckDB file, derived directory and warehouse directory are synthetic:
    the tables report.py reads, two days of prices and forecasts, a dbt manifest with two models
    and one test, and a build manifest."""
    import duckdb

    db = tmp_path / "tiny.duckdb"
    con = duckdb.connect(str(db))
    con.execute("set TimeZone = 'UTC'")
    con.execute(TINY_WAREHOUSE.format(node=NODE))
    con.close()
    warehouse = tmp_path / "warehouse"
    (warehouse / "target").mkdir(parents=True)
    manifest = {
        "nodes": {
            "model.x.a": {"resource_type": "model"},
            "model.x.b": {"resource_type": "model"},
            "test.x.t": {"resource_type": "test"},
            "seed.x.s": {"resource_type": "seed"},
        },
        "sources": {"source.x.s.a": {}},
    }
    (warehouse / "target" / "manifest.json").write_text(json.dumps(manifest))
    derived = tmp_path / "derived"
    derived.mkdir()
    (derived / "_manifest.json").write_text(
        json.dumps({"built_at_utc": "2026-10-02T12:00:00+00:00", "build_seconds": 12.5})
    )
    return dataclasses.replace(
        default_context(), duckdb_path=db, derived_dir=derived, warehouse_dir=warehouse
    )


def test_write_then_check_round_trips_and_check_fails_on_a_changed_value(
    tiny_ctx, tmp_path, capsys
):
    docs, readme = tmp_path / "docs", tmp_path / "README.md"
    readme.write_text(f"# T\n\n{report.RESULTS_START}\nold\n{report.RESULTS_END}\n")
    assert report.write(tiny_ctx, docs, readme) == 0
    results = json.loads((docs / "results.json").read_text())
    assert results["platform"] == {"models": 2, "dbt_tests": 1, "sources": 1, "seeds": 1}
    assert results["generated"]["build_seconds"] == 12.5
    assert results["generated"]["data_through"] == {
        "dam_lmp": "2026-08-03 06:00 UTC",
        "fmm_lmp": "2026-08-03 01:15 UTC",
        "live_forecast": "2026-08-02",
        "replay": "2026-08-02",
    }
    assert [m["metric_id"] for m in results["metrics"]] == [
        "forecast.live.k1.w.mae",
        "supply.r.s.2025.cf",
    ]
    assert (
        results["metrics"][0]["first_date"] == "2026-08-01"
        and results["metrics"][0]["value"] == 6.1
    )
    assert results["windows"] == [  # the windows the metrics quote, in date order; not `unused`
        {
            "window_id": "cy2025",
            "basis": "history",
            "start_date": "2025-01-01",
            "end_date": "2025-12-31",
            "description": "a year",
        },
        {
            "window_id": "w",
            "basis": "live",
            "start_date": "2026-08-01",
            "end_date": "2026-08-02",
            "description": "two days",
        },
    ]
    assert (docs / "results.md").read_text() == report.render_results_md(results)
    assert report.render_readme_block(results) in readme.read_text()
    assert report.check(tiny_ctx, docs, readme) == 0

    results["metrics"][0]["value"] = 6.2
    (docs / "results.json").write_text(json.dumps(results))
    assert report.check(tiny_ctx, docs, readme) == 1
    assert (
        "forecast.live.k1.w.mae: value 6.2 -> 6.1 (tolerance 0.01 usd_per_mwh)"
        in capsys.readouterr().out
    )


def test_check_fails_when_the_seed_no_longer_says_what_the_windows_table_says(
    tiny_ctx, tmp_path, capsys
):
    """A reworded description or a moved bound in evaluation_windows after --write: the pages
    still render from the committed JSON, so only the comparison with the seed can notice."""
    import duckdb

    docs, readme = tmp_path / "docs", tmp_path / "README.md"
    assert report.write(tiny_ctx, docs, readme) == 0
    assert report.check(tiny_ctx, docs, readme) == 0
    con = duckdb.connect(str(tiny_ctx.duckdb_path))
    con.execute("update seeds.evaluation_windows set description = 'changed' where window_id = 'w'")
    con.close()
    assert report.check(tiny_ctx, docs, readme) == 1
    out = capsys.readouterr().out
    assert "[report] 1 difference(s) against" in out
    assert "windows block, w: description 'two days' -> 'changed'" in out


def test_check_reports_a_stale_rendered_page_with_a_diff(tiny_ctx, tmp_path, capsys):
    docs, readme = tmp_path / "docs", tmp_path / "README.md"
    assert report.write(tiny_ctx, docs, readme) == 0
    out = capsys.readouterr().out
    assert "no <!-- results:start --> / <!-- results:end --> markers; README block skipped" in out
    (docs / "results.md").write_text("stale\n")
    assert report.check(tiny_ctx, docs, readme) == 1
    assert "+# Results" in capsys.readouterr().out


def test_write_refuses_to_run_without_a_warehouse(tiny_ctx, tmp_path):
    missing = dataclasses.replace(tiny_ctx, duckdb_path=tmp_path / "none.duckdb")
    with pytest.raises(SystemExit, match="run `make warehouse` first"):
        report.write(missing, tmp_path / "docs", tmp_path / "README.md")


def _dashboard_keys():
    """The keys dashboard/build_data.py writes: the `data = {...}` literal, read without
    running the script."""
    tree = ast.parse((REPO_ROOT / "dashboard" / "build_data.py").read_text())
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Assign)
            and isinstance(node.targets[0], ast.Name)
            and node.targets[0].id == "data"
        ):
            return {key.value for key in node.value.keys}
    raise AssertionError("dashboard/build_data.py no longer assigns `data = {...}`")


def test_dashboard_export_carries_the_keys_the_dashboard_reads(tiny_ctx):
    bundle = report.dashboard_export(tiny_ctx)
    assert _dashboard_keys() <= set(bundle)
    assert set(bundle["latest"]) == {
        "date",
        "issued_at",
        "model_gen",
        "he",
        "p10",
        "p50",
        "p90",
        "prev_date",
        "prev_actual",
    }
    assert (
        bundle["latest"]["date"] == "2026-08-02" and bundle["latest"]["prev_date"] == "2026-08-01"
    )
    assert len(bundle["latest"]["he"]) == 24 and len(bundle["latest"]["prev_actual"]) == 24
    assert [d["date"] for d in bundle["scored"]] == ["2026-08-01", "2026-08-02"]
    assert set(bundle["scored"][0]) == {
        "date",
        "he",
        "p10",
        "p50",
        "p90",
        "actual",
        "mae",
        "coverage",
    }
    assert (
        bundle["live_mae"] == 1.0 and bundle["live_cov"] == 100.0
    )  # p50 = actual + 1, inside the band
    assert bundle["live_window"]["n_days"] == 2 and bundle["live_window"]["window_id"] == "w"
    assert set(bundle["replay_summary"]) == {
        "n_days",
        "n_days_oos",
        "mae_oos",
        "naive_mae_oos",
        "coverage_oos",
        "start",
        "end",
    }
    assert (
        bundle["replay_summary"]["n_days"] == 4
        and bundle["replay_summary"]["start"] == "2026-07-31"
    )
    assert [d["in_sample"] for d in bundle["replay_daily"]] == [1, 0, 0, 0]
    assert set(bundle["features_daily"]) == {
        "date", "load_peak", "solar_peak", "wind_mean", "gas", "outage_mw", "temp_la_max",
        "temp_fresno_max", "lmp_mean", "lmp_peak",
    }  # fmt: skip
    assert set(bundle["hourly"]) == {"ts", "lmp", "net_load"} and len(bundle["hourly"]["ts"]) == 96
    assert bundle["importance"] == []
    json.dumps(bundle, allow_nan=False)


def test_results_json_numbers_carry_twelve_significant_digits(tiny_ctx):
    """The last bits of a double differ between two builds of the same commit (parallel
    aggregation order), so the JSON stops at twelve significant digits and a regeneration
    diffs only on real changes."""
    import duckdb

    con = duckdb.connect(str(tiny_ctx.duckdb_path))
    con.execute(
        "update marts.rpt_published_metrics set value = 6.104103802083334,"
        " baseline_value = 49093.709922286514 where section = 'forecast'"
    )
    con.close()
    (row,) = [m for m in report.read_metrics(tiny_ctx) if m["section"] == "forecast"]
    assert (row["value"], row["baseline_value"]) == (6.10410380208, 49093.7099223)
    assert report.compare_metrics([row], report.read_metrics(tiny_ctx)[:1]) == []


def test_results_json_is_valid_json_without_nan(tiny_ctx, tmp_path):
    import duckdb

    con = duckdb.connect(str(tiny_ctx.duckdb_path))
    con.execute(
        "update marts.rpt_published_metrics set value = 'nan'::double where section = 'supply'"
    )
    con.close()
    with pytest.raises(SystemExit, match=r"supply\.r\.s\.2025\.cf: NaN"):
        report.read_metrics(tiny_ctx)
    assert not (Path(tmp_path) / "docs").exists()
