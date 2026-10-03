"""python -m caiso_platform ingest {run,check,status} ...

run    fetch platform sources into lake/raw/ (chunk by chunk, write-audit-publish)
check  audit registered sources (default: all thirteen); exit 1 on an error, warnings never fail
status one line per registered source: what is on disk and how old it is
"""

from __future__ import annotations

import argparse
import sys
from datetime import date

from caiso_platform.ingest import registry


def _date(text: str) -> date:
    return date.fromisoformat(text)


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="python -m caiso_platform ingest", description=__doc__)
    sub = p.add_subparsers(dest="command", required=True)
    run = sub.add_parser("run", help="fetch platform sources into lake/raw/")
    run.add_argument("--sources", nargs="+", required=True, metavar="NAME")
    run.add_argument("--start", type=_date, default=None, help="first UTC date (inclusive)")
    run.add_argument("--end", type=_date, default=None, help="UTC date after the last one")
    run.add_argument("--mode", choices=["missing", "refetch"], default="missing")
    run.add_argument(
        "--lookback-days", type=int, default=None, help="refetch floor without --start"
    )
    run.add_argument("--no-promote", action="store_true", help="fetch and audit, write nothing")
    check = sub.add_parser("check", help="audit sources (default: every registered source)")
    check.add_argument("--sources", nargs="+", default=None, metavar="NAME")
    sub.add_parser("status", help="one line per registered source")
    return p


def _validate(names: list[str]) -> list[str]:
    unknown = [n for n in names if n not in registry.SOURCES]
    if unknown:
        raise SystemExit(f"unknown source(s) {unknown}; known sources: {sorted(registry.SOURCES)}")
    return names


def _run(a: argparse.Namespace) -> int:
    from caiso_platform.ingest import core

    rc = 0
    for name in _validate(a.sources):
        try:
            result = core.ingest_one(
                name,
                a.start,
                a.end,
                mode=a.mode,
                lookback_days=a.lookback_days,
                promote=not a.no_promote,
            )
        except ValueError as exc:
            raise SystemExit(f"ingest run: {exc}") from None
        print(
            f"[ingest] {result.source} {result.mode} {result.start}..{result.end}: "
            f"requests={result.requests} rows {result.rows_before}->{result.rows_after} "
            f"(+{result.rows_added}, changed {result.rows_changed}, "
            f"quarantined {result.rows_quarantined}) max_ts={result.max_ts_utc} "
            f"lag_h={result.lag_hours} {'ok' if result.ok else 'FAILED'}"
            f"{' (dry run)' if a.no_promote else ''}",
            flush=True,
        )
        for problem in result.problems:
            print(f"[ingest]   {problem}", flush=True)
        if not result.ok:
            rc = 1
    return rc


def _check(a: argparse.Namespace) -> int:
    from caiso_platform.ingest import core

    rc = 0
    for name in _validate(a.sources or list(registry.SOURCES)):
        problems = core.check_one(name)
        errors = [p for p in problems if core.is_error(p)]
        verdict = "ok" if not problems else ("FAILED" if errors else "ok with warnings")
        print(f"[check] {name}: {verdict}", flush=True)
        for problem in problems:
            print(f"[check]   {problem}", flush=True)
        if errors:
            rc = 1
    return rc


def _status(a: argparse.Namespace) -> int:
    from caiso_platform.ingest import core
    from caiso_platform.paths import default_context

    ctx = default_context()
    now = core._utc_now(None)
    print(f"{'source':<18} {'mode':<9} {'host':<11} {'rows':>8} {'first':<19} {'last':<19} lag_h")
    for name, spec in registry.SOURCES.items():
        path = core.source_path(spec, ctx)
        columns = [spec.time_column] if spec.time_column else None
        table = core._read_table(spec, path, columns=columns)
        rows = "missing" if table is None else str(len(table))
        first = last = lag = "-"
        if table is not None and spec.time_column and not table.empty:
            ts = core._parse_ts(table[spec.time_column])
            first, last = ts.min().strftime("%Y-%m-%d %H:%M"), ts.max().strftime("%Y-%m-%d %H:%M")
            lag = f"{(now - ts.max().to_pydatetime()).total_seconds() / 3600:.1f}"
        print(f"{name:<18} {spec.mode:<9} {spec.host:<11} {rows:>8} {first:<19} {last:<19} {lag}")
    return 0


def main(argv: list[str]) -> int:
    a = _parser().parse_args(argv)
    try:
        return {"run": _run, "check": _check, "status": _status}[a.command](a)
    except SystemExit as exc:
        if isinstance(exc.code, str):
            print(exc.code, file=sys.stderr)
            return 2
        raise
