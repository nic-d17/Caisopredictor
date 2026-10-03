"""The refresh summary: what was ingested and checked, and how far the priced data and the
books reach, written as two files under lake/derived/exports/ so that a reader needs neither
an orchestrator's UI nor the warehouse open. Orchestrator-free: the Prefect flows and the Flyte
build task call it, and so can a shell.

`ingest_summary.json` holds one object per registered source: the `IngestResult` fields of a
platform source that was ingested, or the audit problems of a source that was only checked (the
nine external caches always, a platform source on a run without ingest). `pnl_summary.md` holds
the data-through of each price source, the last operating dates of `fct_pnl_daily` for the
book-of-record strategies with their settlement status, and every warning of the run.
"""

from __future__ import annotations

import json
import os
from dataclasses import asdict, is_dataclass
from datetime import UTC, datetime
from pathlib import Path

from caiso_platform.ingest import registry
from caiso_platform.paths import BuildContext

PNL_DAYS = 14  # operating dates of fct_pnl_daily the markdown lists
INGEST_SUMMARY = "ingest_summary.json"
PNL_SUMMARY = "pnl_summary.md"

# The hourly mart sits on the day-ahead spine, so its real-time reach ends with the day-ahead
# cache; the fifteen-minute store shows how far the ingest itself has come.
DATA_THROUGH_SQL = """
select
    max(ts_utc) filter (where da_lmp_usd_mwh is not null)     as da_through,
    max(ts_utc) filter (where rt_fmm_lmp_usd_mwh is not null) as rt_through,
    count(*) filter (where rt_price_status = 'final')         as rt_final_hours,
    count(*) filter (where rt_price_status = 'provisional')   as rt_provisional_hours,
    count(*) filter (where rt_price_status = 'missing')       as rt_missing_hours
from marts.fct_prices_hourly
"""

FMM_THROUGH_SQL = """
select
    max(interval_start_utc)                                   as fmm_through,
    count(*) filter (where price_status = 'final')            as fmm_final_intervals,
    count(*) filter (where price_status = 'provisional')      as fmm_provisional_intervals
from marts.fct_fmm_prices_15min
"""

PNL_SQL = f"""
select opr_date, book, strategy_id, asset_id, forecast_source, settlement_status,
       n_unsettled_lines, market_revenue_usd, degradation_usd, net_pnl_usd
from marts.fct_pnl_daily
where is_book_of_record
  and opr_date in (
      select distinct opr_date from marts.fct_pnl_daily where is_book_of_record
      order by opr_date desc limit {PNL_DAYS}
  )
order by opr_date desc, book, strategy_id, asset_id, forecast_source
"""


def exports_dir(ctx: BuildContext) -> Path:
    return ctx.derived_dir / "exports"


def ingest_row(result) -> dict:
    """An `IngestResult` (or an already flat dict) as the JSON object the summary holds."""
    return asdict(result) if is_dataclass(result) else dict(result)


def check_row(name: str, problems: list[str]) -> dict:
    spec = registry.get(name)
    return {
        "source": name,
        "mode": spec.mode,
        "required": spec.required,
        "problems": list(problems),
        "ok": not any(not p.startswith("warn: ") for p in problems),
    }


def failure_row(name: str, message: str) -> dict:
    """The object of a source whose ingest task did not return a result (an exception or a
    timeout rather than an audited failure)."""
    spec = registry.get(name)
    return {"source": name, "mode": spec.mode, "problems": [message], "ok": False}


def _write_text(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)
    return path


def merge_rows(ingest_rows: list[dict], check_rows: list[dict]) -> list[dict]:
    """One object per registered source, in registry order: the ingest object when the source
    was ingested (with the check's problems added as `check_problems`), the check object
    otherwise, and a bare object for a source neither ingested nor checked."""
    by_ingest = {r["source"]: dict(r) for r in ingest_rows}
    by_check = {r["source"]: dict(r) for r in check_rows}
    out = []
    for name, spec in registry.SOURCES.items():
        if name in by_ingest:
            row = by_ingest[name]
            if name in by_check:
                row["check_problems"] = by_check[name]["problems"]
                row["ok"] = bool(row["ok"]) and by_check[name]["ok"]
            out.append(row)
        elif name in by_check:
            out.append(by_check[name])
        else:
            out.append({"source": name, "mode": spec.mode, "problems": [], "ok": None})
    return out


def write_ingest_summary(
    ingest_rows: list[dict],
    check_rows: list[dict],
    ctx: BuildContext,
    *,
    now: datetime | None = None,
) -> Path:
    body = {
        "generated_at_utc": (now or datetime.now(UTC)).strftime("%Y-%m-%d %H:%M:%S+00:00"),
        "sources": merge_rows(ingest_rows, check_rows),
    }
    return _write_text(exports_dir(ctx) / INGEST_SUMMARY, json.dumps(body, indent=2) + "\n")


def _query(ctx: BuildContext) -> tuple[dict | None, list[dict], list[str]]:
    """The data-through row and the PnL rows, read from the warehouse through a read-only
    connection that is closed before returning (an open connection blocks the next dbt run).
    A missing or half-built warehouse is reported, never raised."""
    import duckdb

    if not ctx.duckdb_path.exists():
        return None, [], [f"warn: warehouse not built: {ctx.duckdb_path} does not exist"]
    warnings: list[str] = []
    through: dict | None = None
    pnl: list[dict] = []
    con = duckdb.connect(str(ctx.duckdb_path), read_only=True)
    try:
        con.execute("set TimeZone = 'UTC'")
        try:
            cur = con.execute(DATA_THROUGH_SQL)
            through = dict(zip([d[0] for d in cur.description], cur.fetchone(), strict=True))
        except duckdb.Error as exc:
            warnings.append(f"warn: fct_prices_hourly not readable: {exc}")
        try:
            cur = con.execute(FMM_THROUGH_SQL)
            fmm = dict(zip([d[0] for d in cur.description], cur.fetchone(), strict=True))
            through = {**(through or {}), **fmm}
        except duckdb.Error as exc:
            warnings.append(f"warn: fct_fmm_prices_15min not readable: {exc}")
        try:
            cur = con.execute(PNL_SQL)
            names = [d[0] for d in cur.description]
            pnl = [dict(zip(names, row, strict=True)) for row in cur.fetchall()]
        except duckdb.Error as exc:
            warnings.append(f"warn: fct_pnl_daily not readable: {exc}")
    finally:
        con.close()
    return through, pnl, warnings


def _stamp(value) -> str:
    if value is None:
        return "none"
    if isinstance(value, datetime):
        value = value.astimezone(UTC) if value.tzinfo else value.replace(tzinfo=UTC)
        return value.strftime("%Y-%m-%d %H:%M UTC")
    return str(value)


def _usd(value) -> str:
    return "null" if value is None else f"{value:,.2f}"


def pnl_summary_markdown(
    ctx: BuildContext,
    *,
    ingest_rows: list[dict] = (),
    check_rows: list[dict] = (),
    warnings: list[str] = (),
    title: str = "Platform refresh",
    now: datetime | None = None,
) -> str:
    """The markdown of `pnl_summary.md`, from the warehouse and the run's own rows."""
    now = now or datetime.now(UTC)
    through, pnl, query_warnings = _query(ctx)
    notes = list(warnings) + query_warnings
    for row in ingest_rows:
        for problem in row.get("problems", []):
            notes.append(f"{row['source']}: {problem}")
    for row in check_rows:
        for problem in row["problems"]:
            notes.append(f"check {row['source']}: {problem}")

    lines = [f"# {title}", "", f"Generated {_stamp(now)}.", ""]
    lines += ["## Data through", ""]
    if not through:
        lines.append("No price mart to read.")
    else:
        lines += [
            "| price source | last priced interval (UTC) | final | provisional | missing |",
            "|---|---|---|---|---|",
        ]
        if "da_through" in through:
            lines += [
                f"| day-ahead LMP, hourly (`fct_prices_hourly.da_lmp_usd_mwh`) | "
                f"{_stamp(through['da_through'])} | | | |",
                f"| real-time FMM on the day-ahead hours (`rt_fmm_lmp_usd_mwh`) | "
                f"{_stamp(through['rt_through'])} | {through['rt_final_hours']:,} | "
                f"{through['rt_provisional_hours']:,} | {through['rt_missing_hours']:,} |",
            ]
        if "fmm_through" in through:
            lines.append(
                f"| real-time FMM, fifteen-minute store (`fct_fmm_prices_15min`) | "
                f"{_stamp(through['fmm_through'])} | {through['fmm_final_intervals']:,} | "
                f"{through['fmm_provisional_intervals']:,} | |"
            )
    lines += ["", f"## Daily PnL, book-of-record strategies, last {PNL_DAYS} operating dates", ""]
    if not pnl:
        lines.append("No book-of-record rows in `fct_pnl_daily`.")
    else:
        lines += [
            "| opr_date | book | strategy | asset | forecast source | status | unsettled lines "
            "| market revenue (USD) | degradation (USD) | net PnL (USD) |",
            "|---|---|---|---|---|---|---|---|---|---|",
        ]
        for r in pnl:
            lines.append(
                f"| {r['opr_date']} | {r['book']} | {r['strategy_id']} | {r['asset_id']} | "
                f"{r['forecast_source']} | {r['settlement_status']} | {r['n_unsettled_lines']} | "
                f"{_usd(r['market_revenue_usd'])} | {_usd(r['degradation_usd'])} | "
                f"{_usd(r['net_pnl_usd'])} |"
            )
        lines += [
            "",
            "Simulated positions, hub prices, no fees or uplift. A day with any unsettled line "
            "has null dollars; a provisional day can still move.",
        ]
    lines += ["", "## Warnings", ""]
    lines += [f"- {note}" for note in notes] if notes else ["None."]
    return "\n".join(lines) + "\n"


def write_pnl_summary(ctx: BuildContext, **kw) -> Path:
    return _write_text(exports_dir(ctx) / PNL_SUMMARY, pnl_summary_markdown(ctx, **kw))
