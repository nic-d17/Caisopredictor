"""The single build command: Python fact steps, then dbt, from committed files only.

Every entry point that runs dbt (this module, the orchestrators, the ad hoc simulator build)
goes through `dbt_build`, so `dbt deps`, the run-results copy and the build timings are done
one way.
"""

from __future__ import annotations

import argparse
import importlib
import json
import os
import shutil
import subprocess
import sys
import time
from collections.abc import Sequence
from pathlib import Path

from caiso_platform.io import FactResult, update_manifest, write_manifest
from caiso_platform.paths import BuildContext, default_context

# Order matters: forecasts lands what replay wrote; bids and dispatch read the landed forecasts.
FACT_STEPS: tuple[tuple[str, str], ...] = (
    ("replay", "caiso_platform.facts.replay:build"),
    ("forecasts", "caiso_platform.facts.forecasts:build"),
    ("bids", "caiso_platform.facts.bids:build"),
    ("dispatch", "caiso_platform.facts.dispatch:build"),
    ("generation", "caiso_platform.facts.generation:build"),
)


def _resolve(dotted: str):
    module, _, attr = dotted.partition(":")
    return getattr(importlib.import_module(module), attr)


def run_facts(ctx: BuildContext, only: Sequence[str] | None = None) -> list[FactResult]:
    """Run the fact steps (all, or `only` the named ones). A full run writes
    lake/derived/_manifest.json with the rows and time range of every table and the wall
    seconds of every step."""
    known = [name for name, _ in FACT_STEPS]
    unknown = sorted(set(only or ()) - set(known))
    if unknown:
        raise SystemExit(f"unknown fact step(s) {unknown}; choose from {known}")
    results: list[FactResult] = []
    seconds: dict[str, float] = {}
    for name, dotted in FACT_STEPS:
        if only and name not in only:
            continue
        print(f"[build] facts: {name}", flush=True)
        t0 = time.monotonic()
        results += _resolve(dotted)(ctx)
        seconds[f"facts.{name}"] = round(time.monotonic() - t0, 3)
    if not only:
        write_manifest(results, ctx, step_seconds=seconds)
    return results


def dbt_vars(ctx: BuildContext) -> dict[str, str]:
    return {
        "data_dir": str(ctx.data_dir),
        "forecasts_dir": str(ctx.forecasts_dir),
        "lake_raw_dir": str(ctx.lake_raw_dir),
        "derived_dir": str(ctx.derived_dir),
        "node": ctx.node,
    }


def run_dbt(args: Sequence[str], ctx: BuildContext) -> int:
    """dbt as a subprocess with cwd = warehouse/. dbt-duckdb resolves relative paths against the
    cwd, the DuckDB file lock is released when the child exits, and callers need no dbt import."""
    args = list(args)
    cmd = [str(Path(sys.executable).parent / "dbt"), *args, "--profiles-dir", "."]
    if args and args[0] not in ("deps", "clean", "debug"):
        cmd += ["--vars", json.dumps(dbt_vars(ctx))]
    env = dict(
        os.environ,
        CAISO_DUCKDB_PATH=str(ctx.duckdb_path),
        DBT_SEND_ANONYMOUS_USAGE_STATS="false",
    )
    ctx.duckdb_path.parent.mkdir(parents=True, exist_ok=True)
    print(f"[build] dbt {' '.join(args)}", flush=True)
    return subprocess.run(cmd, cwd=ctx.warehouse_dir, env=env).returncode


def ensure_dbt_packages(ctx: BuildContext) -> int:
    """`dbt deps` only when warehouse/dbt_packages is missing: the one network step of a build,
    needed once per clone."""
    if (ctx.warehouse_dir / "dbt_packages").exists():
        return 0
    return run_dbt(["deps"], ctx)


def dbt_build(
    ctx: BuildContext,
    *,
    select: Sequence[str] | None = None,
    exclude: Sequence[str] | None = None,
    extra_args: Sequence[str] = (),
    docs: bool = False,
) -> int:
    """`dbt build` with the project's packages in place. A full build (no selection) keeps a copy
    of run_results.json under lake/derived/ (dbt docs generate overwrites the original) and
    records its wall seconds in the build manifest."""
    seconds: dict[str, float] = {}
    t0 = time.monotonic()
    if rc := ensure_dbt_packages(ctx):
        return rc
    seconds["dbt_deps"] = round(time.monotonic() - t0, 3)
    args = ["build"]
    if select:
        args += ["--select", *select]
    if exclude:
        args += ["--exclude", *exclude]
    args += list(extra_args)
    t0 = time.monotonic()
    rc = run_dbt(args, ctx)
    seconds["dbt_build"] = round(time.monotonic() - t0, 3)
    if rc:
        return rc
    results = ctx.warehouse_dir / "target" / "run_results.json"
    if results.exists() and not select:
        ctx.derived_dir.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(results, ctx.derived_dir / "run_results_build.json")
    if docs:
        t0 = time.monotonic()
        rc = run_dbt(["docs", "generate", "--static"], ctx)
        seconds["dbt_docs"] = round(time.monotonic() - t0, 3)
        if rc:
            return rc
    if not select:
        update_manifest(ctx, step_seconds=seconds)
    return 0


def build(
    ctx: BuildContext,
    *,
    skip_facts: bool = False,
    select: Sequence[str] | None = None,
    exclude: Sequence[str] | None = None,
    docs: bool = False,
) -> int:
    if not skip_facts:
        run_facts(ctx)
    return dbt_build(ctx, select=select, exclude=exclude, docs=docs)


def main(argv: list[str]) -> int:
    p = argparse.ArgumentParser(prog="python -m caiso_platform build", description=__doc__)
    p.add_argument("--skip-facts", action="store_true", help="dbt only; reuse lake/derived")
    p.add_argument("--select", nargs="+", default=None, help="dbt node selection")
    p.add_argument("--exclude", nargs="+", default=None, help="dbt nodes to exclude")
    p.add_argument("--docs", action="store_true", help="also generate the static dbt docs")
    a = p.parse_args(argv)
    return build(
        default_context(),
        skip_facts=a.skip_facts,
        select=a.select,
        exclude=a.exclude,
        docs=a.docs,
    )


def facts_main(argv: list[str]) -> int:
    p = argparse.ArgumentParser(prog="python -m caiso_platform facts")
    p.add_argument("steps", nargs="*", help=f"subset of {[n for n, _ in FACT_STEPS]}")
    a = p.parse_args(argv)
    for r in run_facts(default_context(), a.steps or None):
        print(f"[facts] {r.table}: {r.rows:,} rows -> {r.path}")
    return 0


def dbt_main(argv: list[str]) -> int:
    """python -m caiso_platform dbt -- <dbt args>: dbt with the right cwd, profile and vars."""
    args = argv[1:] if argv[:1] == ["--"] else argv
    return run_dbt(args, default_context())
