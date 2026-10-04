"""python -m caiso_platform report --write | --check

Every published number travels through here. `--write` reads `marts.rpt_published_metrics` from
the built warehouse and writes `docs/results.json` (numbers at twelve significant digits: far
beyond every tolerance and the display precision, and short of the last bits of a double, which
DuckDB's parallel aggregation order changes from one build of the same commit to the next),
renders `docs/results.md` and the README results block from that JSON, and exports the
dashboard bundle under `lake/derived/exports/`. `--check` recomputes the metrics from the
current warehouse, compares them with the committed JSON by metric id under one tolerance per
unit, compares the platform and windows blocks exactly, and re-renders both pages from the
committed JSON, which must match the files. The `generated` block (data commit, build time,
data-through stamps) is rendered and never compared: it differs on every build.
"""

from __future__ import annotations

import argparse
import difflib
import json
import math
import os
import subprocess
from collections.abc import Sequence
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path

import pandas as pd

from caiso_platform.io import manifest_path
from caiso_platform.paths import BuildContext, default_context
from caiso_platform.seeds import read_seed

RESULTS_START = "<!-- results:start -->"
RESULTS_END = "<!-- results:end -->"

# One rounding rule per unit, shared by every renderer: decimals shown and the display template.
UNITS: dict[str, tuple[int, str]] = {
    "usd_per_mwh": (2, "{} $/MWh"),
    "usd": (0, "${}"),
    "usd_per_mw_day": (2, "{} $/MW-day"),
    "usd_per_kw_year": (2, "{} $/kW-yr"),
    "usd_per_mw_year": (0, "{} $/MW-yr"),
    "ratio": (3, "{}"),
    "days": (0, "{} days"),
    "hours": (0, "{} hours"),
    "tstat": (2, "t = {}"),
    "count": (0, "{}"),
    "seconds": (0, "{} s"),
}
# Tolerances of --check. Day, hour and item counts are exact. Prices, ratios and t-statistics
# are compared at the precision they are shown with. Dollar sums get a floor: the daily LP has
# alternative optima on a couple of days worth up to about $18 of settled revenue, so a
# difference metric between two strategies could otherwise flip the check between platforms.
EXACT_UNITS = frozenset({"days", "hours", "count"})
HUNDREDTH_UNITS = frozenset({"usd_per_mwh", "ratio", "tstat", "usd_per_kw_year", "usd_per_mw_day"})
DOLLAR_UNITS = frozenset({"usd", "usd_per_mw_year"})
DOLLAR_FLOOR = 25.0

# Everything but the two numbers is compared exactly: a changed window, label or caveat is a
# change to what is published.
EXACT_FIELDS = (
    "section", "label", "unit", "window_id", "n_days", "n_days_in_window", "n_days_provisional",
    "first_date", "last_date", "baseline_label", "caveat", "source_model", "is_headline",
    "display_order",
)  # fmt: skip

SECTION_ORDER = ("storage", "trading", "supply", "forecast", "prices")
SECTION_TITLES = {
    "storage": "Storage",
    "trading": "Trading",
    "supply": "Supply",
    "forecast": "Forecast skill",
    "prices": "Prices",
}
# Within a section of the results page, a book reads in the order of its strategies' roles: the
# book of record, then the sensitivities, the baselines and the bound, in the strategies seed's
# order within a role (a reader meets the book of record first, not the price taker whose id
# sorts first).
ROLE_ORDER = ("strategy", "sensitivity", "baseline", "bound")
SPAN_SHOWN_BELOW = 0.98


def round_value(value: float, unit: str) -> float:
    decimals = UNITS[unit][0]
    rounded = round(float(value), decimals)
    return 0.0 if rounded == 0 else rounded  # no "-0.00"


def format_value(value: float | None, unit: str) -> str:
    if value is None:
        return ""
    decimals, template = UNITS[unit]
    text = f"{round_value(value, unit):,.{decimals}f}"
    if template.startswith("$") and text.startswith("-"):
        return "-" + template.format(text[1:])
    return template.format(text)


def tolerance(value: float, unit: str) -> float:
    """Absolute tolerance of --check for a value of this unit."""
    if unit in EXACT_UNITS:
        return 0.0
    if unit in HUNDREDTH_UNITS:
        return 0.01
    if unit in DOLLAR_UNITS:
        return max(1e-4 * abs(value), DOLLAR_FLOOR)
    raise ValueError(f"unit {unit!r} is not a comparable metric unit")


def _compare_number(metric_id: str, field: str, expected, actual, unit: str) -> list[str]:
    if expected is None and actual is None:
        return []
    if expected is None or actual is None:
        return [f"{metric_id}: {field} {expected!r} -> {actual!r}"]
    tol = tolerance(expected, unit)
    if abs(actual - expected) > tol:
        return [f"{metric_id}: {field} {expected!r} -> {actual!r} (tolerance {tol:g} {unit})"]
    return []


def compare_metrics(expected: list[dict], actual: list[dict]) -> list[str]:
    """The comparison behind --check: `expected` is the committed results.json's metric list,
    `actual` the rows read from a warehouse. Returns one line per difference; empty when the
    two agree. Missing and extra ids fail; values and baselines are compared under the
    tolerance of their unit; every other field exactly."""
    exp = {m["metric_id"]: m for m in expected}
    act = {m["metric_id"]: m for m in actual}
    problems = [
        f"{mid}: in results.json but not in the warehouse" for mid in sorted(set(exp) - set(act))
    ]
    problems += [
        f"{mid}: in the warehouse but not in results.json" for mid in sorted(set(act) - set(exp))
    ]
    for mid in sorted(set(exp) & set(act)):
        e, a = exp[mid], act[mid]
        for field in ("value", "baseline_value"):
            problems += _compare_number(mid, field, e.get(field), a.get(field), e["unit"])
        for field in EXACT_FIELDS:
            if e.get(field) != a.get(field):
                problems.append(f"{mid}: {field} {e.get(field)!r} -> {a.get(field)!r}")
    return problems


WINDOW_FIELDS = ("basis", "start_date", "end_date", "description")


def compare_windows(expected: list[dict], actual: list[dict]) -> list[str]:
    """The windows block of the committed results.json against the one the warehouse's seed
    gives the same metrics: the table that tells a reader what a window id means and when it
    closes is published text too, so a reworded description, a moved bound or a window that no
    longer exists is a difference. One line per differing window."""
    exp = {w["window_id"]: w for w in expected}
    act = {w["window_id"]: w for w in actual}
    problems = [
        f"windows block, {wid}: in results.json but not in the warehouse"
        for wid in sorted(set(exp) - set(act))
    ]
    problems += [
        f"windows block, {wid}: in the warehouse but not in results.json"
        for wid in sorted(set(act) - set(exp))
    ]
    for wid in sorted(set(exp) & set(act)):
        for field in WINDOW_FIELDS:
            if exp[wid].get(field) != act[wid].get(field):
                problems.append(
                    f"windows block, {wid}: {field} {exp[wid].get(field)!r}"
                    f" -> {act[wid].get(field)!r}"
                )
    if not problems and list(exp) != list(act):
        problems.append("windows block: the same windows in a different order")
    return problems


# ---------------------------------------------------------------------------------------------
# Reading the warehouse


def _connect(ctx: BuildContext):
    """Read-only, session zone UTC; callers close promptly, an open handle blocks dbt."""
    import duckdb

    con = duckdb.connect(str(ctx.duckdb_path), read_only=True)
    con.execute("set TimeZone = 'UTC'")
    return con


def _rows(con, sql: str, params: Sequence = ()) -> list[dict]:
    cur = con.execute(sql, list(params))
    names = [d[0] for d in cur.description]
    return [dict(zip(names, row, strict=True)) for row in cur.fetchall()]


JSON_DIGITS = 12  # significant digits of a published number in results.json


def _jsonable(value):
    if isinstance(value, datetime):
        return value.strftime("%Y-%m-%d %H:%M UTC")
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, Decimal):
        value = float(value)
    if isinstance(value, float):
        if math.isnan(value):
            raise ValueError("NaN is not a number the report can publish")
        return float(f"{value:.{JSON_DIGITS}g}")
    return value


def read_metrics(ctx: BuildContext) -> list[dict]:
    """Every row of marts.rpt_published_metrics, sorted by metric_id, JSON-ready. A NaN value
    is a defect of the metric and is refused here rather than written as null."""
    con = _connect(ctx)
    try:
        rows = _rows(con, "select * from marts.rpt_published_metrics order by metric_id")
    finally:
        con.close()
    metrics = []
    for row in rows:
        try:
            metrics.append({k: _jsonable(v) for k, v in row.items()})
        except ValueError as exc:
            raise SystemExit(f"{row['metric_id']}: {exc}") from None
    return metrics


def data_commit(root: Path) -> str | None:
    """The commit the data was built from: the last one that touched the production caches or
    the platform's raw lake, leaving out the lake's provenance page, which is prose. Null outside
    a git checkout."""
    try:
        out = subprocess.run(
            ["git", "log", "-1", "--format=%H", "--", "data", "forecasts", "lake/raw",
             ":(exclude)lake/raw/README.md"],
            cwd=root, capture_output=True, text=True, check=True,
        )  # fmt: skip
    except (OSError, subprocess.CalledProcessError):
        return None
    return out.stdout.strip() or None


def generated_block(ctx: BuildContext) -> dict:
    manifest = json.loads(manifest_path(ctx).read_text()) if manifest_path(ctx).exists() else {}
    con = _connect(ctx)
    try:
        through = _rows(
            con,
            """
            select
                (select max(ts_utc) from marts.fct_dam_prices_hourly)          as dam_lmp,
                (select max(interval_start_utc) from marts.fct_fmm_prices_15min) as fmm_lmp,
                (select max(opr_date) from marts.fct_forecast_hourly
                  where forecast_source = 'live')                              as live_forecast,
                (select max(opr_date) from marts.fct_forecast_hourly
                  where forecast_source = 'replay')                            as replay
            """,
        )[0]
    finally:
        con.close()
    return {
        "data_commit": data_commit(ctx.repo_root),
        "built_at_utc": manifest.get("built_at_utc"),
        "build_seconds": manifest.get("build_seconds"),
        "data_through": {k: _jsonable(v) for k, v in through.items()},
    }


def platform_block(ctx: BuildContext) -> dict:
    """Counts from dbt's manifest. `dbt_tests` counts dbt data tests (generic and singular);
    the pytest suites are not counted anywhere on the results pages."""
    path = ctx.warehouse_dir / "target" / "manifest.json"
    if not path.exists():
        raise SystemExit(f"{path} is missing: run `make warehouse` first")
    nodes = json.loads(path.read_text())
    kinds = [n["resource_type"] for n in nodes["nodes"].values()]
    return {
        "models": kinds.count("model"),
        "dbt_tests": kinds.count("test"),
        "sources": len(nodes["sources"]),
        "seeds": kinds.count("seed"),
    }


def windows_block(ctx: BuildContext, metrics: list[dict]) -> list[dict]:
    """The evaluation windows the metrics quote, with their meaning, so the results page can
    say what `oos_pristine` is without a reader opening the seed."""
    used = sorted({m["window_id"] for m in metrics if m["window_id"]})
    if not used:
        return []
    con = _connect(ctx)
    try:
        rows = _rows(
            con,
            "select window_id, basis, start_date, end_date, description"
            " from seeds.evaluation_windows where window_id in (select unnest(?::varchar[]))"
            " order by start_date, window_id",
            [used],
        )
    finally:
        con.close()
    return [{k: _jsonable(v) for k, v in r.items()} for r in rows]


def results_document(ctx: BuildContext) -> dict:
    if not ctx.duckdb_path.exists():
        raise SystemExit(f"{ctx.duckdb_path} is missing: run `make warehouse` first")
    metrics = read_metrics(ctx)
    return {
        "generated": generated_block(ctx),
        "platform": platform_block(ctx),
        "windows": windows_block(ctx, metrics),
        "metrics": metrics,
    }


# ---------------------------------------------------------------------------------------------
# Rendering


def _days_cell(m: dict) -> str:
    """Settled days, against the window's calendar days when they differ, with the real span
    when the days cover less than 98% of the window: nothing hides a short window behind a
    calendar label."""
    n, total = m.get("n_days"), m.get("n_days_in_window")
    if n is None:
        return ""
    if total is None or n == total:
        return f"{n:d}"
    text = f"{n:d} of {total:d}"
    if n < SPAN_SHOWN_BELOW * total:
        text += f" ({m['first_date']} to {m['last_date']})"
    return text


def _baseline_cell(m: dict) -> str:
    if m.get("baseline_label") is None:
        return ""
    return f"{m['baseline_label']}: {format_value(m['baseline_value'], m['unit'])}"


def _what(m: dict) -> str:
    """The label, then the key path of the source row (the id without section and metric key)
    minus the window, which has its own column: `MAE of the P50, live k1`,
    `Capacity factor, solar_mojave_100mw curtail_negative 2025`."""
    parts = m["metric_id"].split(".")[1:-1]
    context = " ".join(p for p in parts if p != m.get("window_id"))
    return m["label"] + (f", {context}" if context else "")


def _escape(text: str | None) -> str:
    return (text or "").replace("|", "\\|")


def _sections(metrics: list[dict]) -> list[str]:
    present = {m["section"] for m in metrics}
    ordered = [s for s in SECTION_ORDER if s in present]
    return ordered + sorted(present - set(SECTION_ORDER))


def _strategy_ranks() -> dict[str, tuple[int, int]]:
    """Each strategy's place on the page, from the strategies seed: its role's position in
    ROLE_ORDER, then its row in the seed."""
    seed = read_seed("strategies")
    roles = zip(seed["strategy_id"], seed["role"], strict=True)
    return {
        sid: (ROLE_ORDER.index(role) if role in ROLE_ORDER else len(ROLE_ORDER), i)
        for i, (sid, role) in enumerate(roles)
    }


def _section_rows(metrics: list[dict], section: str, ranks: dict) -> list[dict]:
    """The section's rows in id order, except that a strategy segment of the id sorts by the
    strategy's role, not its spelling: a book reads from its book of record, and within an
    asset or a resource the strategies keep that order too."""

    def key(m: dict) -> tuple:
        return tuple((0, ranks[p]) if p in ranks else (1, p) for p in m["metric_id"].split("."))

    return sorted((m for m in metrics if m["section"] == section), key=key)


def _platform_sentence(results: dict) -> str:
    g, p, t = results["generated"], results["platform"], results["generated"]["data_through"]
    seconds = g.get("build_seconds")
    build = (
        f"a clean clone builds in {seconds:.0f} s"
        if seconds is not None
        else "build time not recorded"
    )
    return (
        f"Platform: {p['models']} models, {p['dbt_tests']} dbt data tests, {p['sources']} sources,"
        f" {p['seeds']} seeds; {build}; data through day-ahead prices {t['dam_lmp']},"
        f" fifteen-minute prices {t['fmm_lmp']}, live forecasts {t['live_forecast']},"
        f" replay {t['replay']} (data commit"
        f" `{g.get('data_commit') or 'none: not a git checkout'}`)."
    )


def render_results_md(results: dict) -> str:
    metrics = results["metrics"]
    lines = [
        "# Results",
        "",
        "Every number on this page is a row of `marts.rpt_published_metrics`. `make report` "
        "(`python -m caiso_platform report --write`) writes `docs/results.json` (twelve "
        "significant digits) and renders this page from it; `make report-check` recomputes every "
        "row from the current warehouse and compares it with the JSON under one tolerance per "
        "unit, then re-renders this page and the README block and requires them to match.",
        "",
        _platform_sentence(results),
        "",
        "A row names the closed window it was measured on and the settled days inside it; when "
        "those days cover less than 98% of the window's calendar days the row also shows the first "
        "and last day it covers. A baseline is measured on the same days.",
    ]
    if results.get("windows"):
        lines += [
            "",
            "## Windows",
            "",
            "| window | basis | from | to | meaning |",
            "|---|---|---|---|---|",
        ]
        for w in results["windows"]:
            lines.append(
                f"| {w['window_id']} | {w['basis']} | {w['start_date']} | {w['end_date']} "
                f"| {_escape(w['description'])} |"
            )
    ranks = _strategy_ranks()
    for section in _sections(metrics):
        lines += [
            "",
            f"## {SECTION_TITLES.get(section, section.capitalize())}",
            "",
            "| metric | what | value | baseline | window | days | caveat |",
            "|---|---|---|---|---|---|---|",
        ]
        for m in _section_rows(metrics, section, ranks):
            value = format_value(m["value"], m["unit"])
            lines.append(
                f"| `{m['metric_id']}` | {_escape(_what(m))} | {value}"
                f" | {_escape(_baseline_cell(m))} | {m.get('window_id') or ''} | {_days_cell(m)}"
                f" | {_escape(m.get('caveat'))} |"
            )
    return "\n".join(lines) + "\n"


def render_readme_block(results: dict) -> str:
    """The README results block, markers included: one line per headline metric in display
    order, then the platform facts. About thirty lines."""
    headline = sorted(
        (m for m in results["metrics"] if m["is_headline"]), key=lambda m: m["display_order"]
    )
    lines = [
        RESULTS_START,
        "Headline rows of [`docs/results.md`](docs/results.md), each measured on a closed window "
        "with the settled days it covers; `make report` regenerates this block and "
        "`make report-check` verifies it against the warehouse.",
        "",
        "| what | value | baseline | window | days |",
        "|---|---|---|---|---|",
    ]
    for m in headline:
        lines.append(
            f"| {_escape(_what(m))} | {format_value(m['value'], m['unit'])}"
            f" | {_escape(_baseline_cell(m))} | {m.get('window_id') or ''} | {_days_cell(m)} |"
        )
    lines += ["", _platform_sentence(results), RESULTS_END]
    return "\n".join(lines)


def splice_readme(text: str, block: str) -> str | None:
    """`text` with everything from the start marker to the end marker replaced by `block`;
    None when the markers are absent (nothing is changed then)."""
    start, end = text.find(RESULTS_START), text.find(RESULTS_END)
    if start < 0 or end < start:
        return None
    return text[:start] + block + text[end + len(RESULTS_END) :]


# ---------------------------------------------------------------------------------------------
# Dashboard export, in the shape dashboard/build_data.py writes


def _r2(x) -> float | None:
    return None if x is None or pd.isna(x) else round(float(x), 2)


def _pct(x) -> float:
    return round(float(x) * 100, 1)


def _day(x) -> str:
    return pd.Timestamp(x).strftime("%Y-%m-%d")


def dashboard_export(ctx: BuildContext) -> dict:
    """The dashboard's JSON bundle from warehouse tables: live days are the position-eligible
    issues scored so far (the tile and its day count agree with each other; the closed-window
    figure the README quotes travels alongside as `live_window`), the replay tiles come from
    the published skill row, and `importance` is empty because the warehouse holds no
    importance table."""
    con = _connect(ctx)
    try:
        latest = con.execute(
            "select opr_date, he_pt, p10, p50, p90, issued_at_utc, model_gen"
            " from marts.fct_forecast_hourly"
            " where forecast_source = 'live' and node = ? and opr_date = ("
            "   select max(opr_date) from marts.fct_forecast_hourly"
            "   where forecast_source = 'live' and node = ?)"
            " order by hour_seq",
            [ctx.node, ctx.node],
        ).df()
        if latest.empty:
            raise SystemExit("no position-eligible live forecast in the warehouse")
        fc_date = pd.Timestamp(latest["opr_date"].iloc[0])
        prev_day = (fc_date - pd.Timedelta(days=1)).date()
        prev = con.execute(
            "select lmp_usd_mwh from marts.fct_dam_prices_hourly"
            " where node = ? and opr_date = ? order by hour_seq",
            [ctx.node, prev_day],
        ).df()
        scored = con.execute(
            "select e.opr_date, e.he_pt, e.p10, e.p50, e.p90, e.actual_usd_mwh"
            " from marts.fct_forecast_error_hourly e"
            " join marts.fct_forecast_error_daily d"
            "   using (forecast_source, horizon_days, node, opr_date)"
            " where e.forecast_source = 'live' and e.horizon_days = 1 and e.node = ?"
            " order by e.opr_date, e.hour_seq",
            [ctx.node],
        ).df()
        replay_daily = con.execute(
            "select opr_date, mae, naive_mae, coverage, actual_mean, in_sample from ("
            "   select opr_date,"
            "     avg(abs_error_usd_mwh)                           as mae,"
            "     avg(abs(naive_recent_usd_mwh - actual_usd_mwh))  as naive_mae,"
            "     avg(case when in_band then 1.0 else 0.0 end)     as coverage,"
            "     avg(actual_usd_mwh)                              as actual_mean,"
            "     bool_or(in_sample)                               as in_sample,"
            "     count(*)                                         as n_hours,"
            "     count(actual_usd_mwh)                            as n_priced,"
            "     bool_and(is_complete_day)                        as is_complete"
            "   from marts.fct_forecast_error_hourly"
            "   where forecast_source = 'replay' and horizon_days = 1 and node = ?"
            "   group by opr_date)"
            " where is_complete and n_priced = n_hours order by opr_date",
            [ctx.node],
        ).df()
        # The published k=1 rows: every out-of-sample replay day, and the live windows (the
        # newest one is exported).
        skill = con.execute(
            "select forecast_source, window_id, n_days, first_date, last_date, mae_usd_mwh,"
            " mae_naive_recent_usd_mwh, coverage_p10_p90 from marts.rpt_forecast_skill"
            " where horizon_days = 1 and node = ?"
            " and (window_id = 'oos_all' or forecast_source = 'live')"
            " order by last_date",
            [ctx.node],
        ).df()
        start_day, h_start = (
            (fc_date - pd.Timedelta(days=60)).date(),
            (fc_date - pd.Timedelta(days=13)).date(),
        )
        feat = con.execute(
            """
            select
                p.opr_date,
                max(f.load_forecast_mw)   as load_peak,
                max(f.solar_forecast_mw)  as solar_peak,
                avg(f.wind_forecast_mw)   as wind_mean,
                avg(f.gas_index)          as gas,
                avg(f.outage_mw)          as outage_mw,
                max(la.temperature_c)     as temp_la_max,
                max(fr.temperature_c)     as temp_fresno_max,
                avg(p.lmp_usd_mwh)        as lmp_mean,
                max(p.lmp_usd_mwh)        as lmp_peak
            from marts.fct_dam_prices_hourly p
            left join marts.fct_market_fundamentals_hourly f using (ts_utc)
            left join marts.fct_weather_forecast_hourly la
                on la.ts_utc = p.ts_utc and la.site = 'los_angeles' and la.lead_days = 1
            left join marts.fct_weather_forecast_hourly fr
                on fr.ts_utc = p.ts_utc and fr.site = 'fresno' and fr.lead_days = 1
            where p.node = ? and p.opr_date between ? and ?
            group by p.opr_date
            order by p.opr_date
            """,
            [ctx.node, start_day, fc_date.date()],
        ).df()
        hourly = con.execute(
            "select p.ts_utc, p.lmp_usd_mwh, f.net_load_forecast_mw"
            " from marts.fct_dam_prices_hourly p"
            " join marts.fct_market_fundamentals_hourly f using (ts_utc)"
            " where p.node = ? and p.opr_date between ? and ? order by p.ts_utc",
            [ctx.node, h_start, fc_date.date()],
        ).df()
    finally:
        con.close()

    scored_days = []
    for d, g in scored.groupby("opr_date", sort=True):
        err = (g["p50"] - g["actual_usd_mwh"]).abs()
        hit = (g["actual_usd_mwh"] >= g["p10"]) & (g["actual_usd_mwh"] <= g["p90"])
        scored_days.append(
            {
                "date": _day(d),
                "he": [int(v) for v in g["he_pt"]],
                "p10": [_r2(v) for v in g["p10"]],
                "p50": [_r2(v) for v in g["p50"]],
                "p90": [_r2(v) for v in g["p90"]],
                "actual": [_r2(v) for v in g["actual_usd_mwh"]],
                "mae": _r2(err.mean()),
                "coverage": _pct(hit.mean()),
            }
        )
    live_err = (scored["p50"] - scored["actual_usd_mwh"]).abs()
    live_hit = (scored["actual_usd_mwh"] >= scored["p10"]) & (
        scored["actual_usd_mwh"] <= scored["p90"]
    )
    issued_at = pd.Timestamp(latest["issued_at_utc"].iloc[0]).tz_convert("UTC")
    ts_pt = pd.to_datetime(hourly["ts_utc"], utc=True).dt.tz_convert("America/Los_Angeles")
    row = skill[skill["forecast_source"] == "replay"].iloc[0]
    live = skill[skill["forecast_source"] == "live"]
    live_window = (
        {
            "window_id": live.iloc[-1]["window_id"],
            "n_days": int(live.iloc[-1]["n_days"]),
            "mae": _r2(live.iloc[-1]["mae_usd_mwh"]),
            "naive_mae": _r2(live.iloc[-1]["mae_naive_recent_usd_mwh"]),
            "coverage": _pct(live.iloc[-1]["coverage_p10_p90"]),
            "start": _day(live.iloc[-1]["first_date"]),
            "end": _day(live.iloc[-1]["last_date"]),
        }
        if len(live)
        else None
    )
    return {
        "node": ctx.node,
        "built_from": "the warehouse (marts.fct_forecast_error_hourly, marts.rpt_forecast_skill,"
        " marts.fct_market_fundamentals_hourly) at data commit "
        f"{data_commit(ctx.repo_root) or 'unknown'}",
        "latest": {
            "date": _day(fc_date),
            "issued_at": issued_at.strftime("%Y-%m-%d %H:%M") + " UTC",
            "model_gen": str(latest["model_gen"].iloc[0]),
            "he": [int(v) for v in latest["he_pt"]],
            "p10": [_r2(v) for v in latest["p10"]],
            "p50": [_r2(v) for v in latest["p50"]],
            "p90": [_r2(v) for v in latest["p90"]],
            "prev_date": _day(prev_day),
            "prev_actual": [_r2(v) for v in prev["lmp_usd_mwh"]],
        },
        "scored": scored_days,
        "live_mae": _r2(live_err.mean()) if len(scored) else None,
        "live_cov": _pct(live_hit.mean()) if len(scored) else None,
        "live_window": live_window,
        "replay_daily": [
            {
                "date": _day(r.opr_date),
                "mae": _r2(r.mae),
                "naive_mae": _r2(r.naive_mae),
                "coverage": _pct(r.coverage),
                "actual_mean": _r2(r.actual_mean),
                "in_sample": int(bool(r.in_sample)),
            }
            for r in replay_daily.itertuples()
        ],
        "replay_summary": {
            "n_days": len(replay_daily),
            "n_days_oos": int(row["n_days"]),
            "mae_oos": _r2(row["mae_usd_mwh"]),
            "naive_mae_oos": _r2(row["mae_naive_recent_usd_mwh"]),
            "coverage_oos": _pct(row["coverage_p10_p90"]),
            "start": _day(row["first_date"]),
            "end": _day(row["last_date"]),
        },
        "features_daily": {
            "date": [_day(d) for d in feat["opr_date"]],
            **{c: [_r2(v) for v in feat[c]] for c in feat.columns if c != "opr_date"},
        },
        "hourly": {
            "ts": ts_pt.dt.strftime("%m-%d %H:%M").tolist(),
            "lmp": [_r2(v) for v in hourly["lmp_usd_mwh"]],
            "net_load": [_r2(v) for v in hourly["net_load_forecast_mw"]],
        },
        "importance": [],
    }


# ---------------------------------------------------------------------------------------------
# Commands


def _write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text)
    os.replace(tmp, path)


def _dump(results: dict) -> str:
    return json.dumps(results, indent=1, allow_nan=False) + "\n"


def write(ctx: BuildContext, docs_dir: Path, readme: Path) -> int:
    results = results_document(ctx)
    _write_text(docs_dir / "results.json", _dump(results))
    _write_text(docs_dir / "results.md", render_results_md(results))
    print(f"[report] {len(results['metrics'])} metrics -> {docs_dir / 'results.json'}, results.md")
    block = render_readme_block(results)
    spliced = splice_readme(readme.read_text(), block) if readme.exists() else None
    if spliced is None:
        print(
            f"[report] {readme}: no {RESULTS_START} / {RESULTS_END} markers; README block skipped"
        )
    else:
        _write_text(readme, spliced)
        print(f"[report] README block rewritten in {readme}")
    export = ctx.derived_dir / "exports" / "dashboard_data.json"
    _write_text(export, json.dumps(dashboard_export(ctx), separators=(",", ":")) + "\n")
    print(f"[report] dashboard bundle -> {export}")
    return 0


def _diff(name: str, expected: str, actual: str) -> list[str]:
    lines = list(
        difflib.unified_diff(
            expected.splitlines(), actual.splitlines(), f"{name} (committed)", f"{name} (rendered)",
            lineterm="", n=1,
        )
    )  # fmt: skip
    return lines[:80] + ([f"... {len(lines) - 80} more diff lines"] if len(lines) > 80 else [])


def check(ctx: BuildContext, docs_dir: Path, readme: Path) -> int:
    path = docs_dir / "results.json"
    if not path.exists():
        raise SystemExit(f"{path} is missing: run `make report` first")
    committed = json.loads(path.read_text())
    if not ctx.duckdb_path.exists():
        raise SystemExit(f"{ctx.duckdb_path} is missing: run `make warehouse` first")
    actual = read_metrics(ctx)
    problems = compare_metrics(committed["metrics"], actual)
    platform = platform_block(ctx)
    if platform != committed["platform"]:
        problems.append(f"platform block {committed['platform']} -> {platform}")
    problems += compare_windows(committed.get("windows", []), windows_block(ctx, actual))
    md = docs_dir / "results.md"
    rendered = render_results_md(committed)
    if not md.exists() or md.read_text() != rendered:
        problems += _diff(str(md), md.read_text() if md.exists() else "", rendered)
    if readme.exists():
        text = readme.read_text()
        spliced = splice_readme(text, render_readme_block(committed))
        if spliced is None:
            print(f"[report] {readme}: no results markers; README block not checked")
        elif spliced != text:
            problems += _diff(str(readme), text, spliced)
    if problems:
        print(f"[report] {len(problems)} difference(s) against {path}:")
        for line in problems:
            print("  " + line)
        return 1
    print(
        f"[report] {len(committed['metrics'])} metrics match {path} within their tolerances; the "
        f"platform and windows blocks match; {md.name} and the README block are current"
    )
    return 0


def main(argv: list[str]) -> int:
    p = argparse.ArgumentParser(prog="python -m caiso_platform report", description=__doc__)
    mode = p.add_mutually_exclusive_group(required=True)
    mode.add_argument(
        "--write",
        action="store_true",
        help="write results.json, results.md, the README block and the dashboard export",
    )
    mode.add_argument(
        "--check", action="store_true", help="recompute and compare with the committed results"
    )
    p.add_argument(
        "--docs-dir",
        type=Path,
        default=None,
        help="where results.json and results.md live (default docs/)",
    )
    p.add_argument(
        "--readme",
        type=Path,
        default=None,
        help="the README whose results block is rewritten (default README.md)",
    )
    a = p.parse_args(argv)
    ctx = default_context()
    docs_dir = a.docs_dir or ctx.repo_root / "docs"
    readme = a.readme or ctx.repo_root / "README.md"
    return write(ctx, docs_dir, readme) if a.write else check(ctx, docs_dir, readme)
