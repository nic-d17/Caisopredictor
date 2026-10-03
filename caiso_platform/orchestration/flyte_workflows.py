"""The Flyte variant: the same ingest core and build behind flytekit tasks that exchange typed
artefacts (`FlyteFile`, `FlyteDirectory`) instead of sharing a directory, so the same code is
correct with one container per task.

The Flyte workflows run by local execution (`pyflyte run`, and the `flyte` CI job). They have
never been registered to a cluster. Retries and per-task containers are cluster features (local
execution runs a `retries=2` task once); on a cluster the committed `data/` and the resource
weather would ship in the image and `base` would come from object storage. flytekit cron has no
timezone, so `30 21 * * *` is UTC and shifts by an hour in Pacific time across DST.

Caching is legitimate on `fetch_fmm_window` because its inputs decide its output: `as_of` is a
constant for a window that closed more than `RT_FINAL_AFTER_DAYS` before `today` (immutable, so
memoised) and today's date for a younger one (fetched at most once a day, so provisional data is
never memoised). `backfill_wf` is `@dynamic` because the window list is only known at run time.
flytekit needs Python below 3.13 (`requirements-flyte.txt`); every local run sets `HOME` to a
scratch directory, or flytekit creates `~/.flyte/`.

    # offline: the audit of the committed directory
    HOME=$(mktemp -d) pyflyte run caiso_platform/orchestration/flyte_workflows.py check_fmm \\
        --raw lake/raw/fmm_lmp
    # real OASIS requests: three days of fifteen-minute prices upserted into a copy of the directory
    HOME=$(mktemp -d) pyflyte run caiso_platform/orchestration/flyte_workflows.py backfill_wf \\
        --start 2026-09-01 --end 2026-09-03 --base lake/raw/fmm_lmp --today 2026-10-02
    # on a Python-3.13-only machine
    uv run --no-project --python 3.12 --with-requirements requirements-flyte.txt pyflyte run ...
    # every task, workflow and the launch plan serialise without a cluster
    pyflyte --pkgs caiso_platform.orchestration.flyte_workflows package --image caiso:dev
"""

from __future__ import annotations

import dataclasses
import os
import shutil
import subprocess
import sys
import tempfile
import typing
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path

import pandas as pd
from flytekit import CronSchedule, LaunchPlan, dynamic, task, workflow
from flytekit.types.directory import FlyteDirectory
from flytekit.types.file import FlyteFile

from caiso_platform import schemas
from caiso_platform.ingest import core, fmm, registry
from caiso_platform.orchestration import summary
from caiso_platform.paths import BuildContext, default_context


class Window(typing.NamedTuple):
    """A request window [start, end) and the date its fetch is keyed on."""

    start: date
    end: date
    as_of: date


SOURCE = "fmm_lmp"
CHUNK_DAYS = registry.get(SOURCE).chunk_days
CLOSED_WINDOW_AS_OF = date(2000, 1, 1)  # the `as_of` of every window old enough to be final
COMMITTED_FMM_DIR = default_context().lake_raw_dir / SOURCE
COMMITTED_BASE = FlyteDirectory(str(COMMITTED_FMM_DIR))


def _lake_from(raw: FlyteDirectory, *, committed_datasets: bool) -> BuildContext:
    """A context on a temporary raw lake whose fmm_lmp directory is the artefact (the node
    subdirectory plus known_gaps.csv) and whose other datasets, when asked for, are copies of
    the committed ones; the derived directory and the DuckDB file sit next to it."""
    root = Path(tempfile.mkdtemp(prefix="caiso-flyte-"))
    lake = root / "raw"
    if committed_datasets:
        shutil.copytree(default_context().lake_raw_dir, lake, ignore=shutil.ignore_patterns(SOURCE))
    shutil.copytree(Path(raw.download()), lake / SOURCE, dirs_exist_ok=True)
    return dataclasses.replace(
        default_context(),
        lake_raw_dir=lake,
        derived_dir=root / "derived",
        duckdb_path=root / "caiso.duckdb",
    )


@task(cache=True, cache_version="1", retries=2, timeout=timedelta(minutes=30))
def fetch_fmm_window(start: date, end: date, as_of: date) -> FlyteFile:
    """One OASIS request for [start, end) through `fmm.fetch_window`, as a CSV of the parsed
    rows. The request waits on the core's throttle and marks it afterwards: local execution
    runs every task body in this one process, so consecutive windows keep the same spacing as
    the chunks of `ingest_one`; on a cluster each task is its own container and the spacing
    between tasks is the platform's to enforce. Intervals the parser quarantines are counted
    and dropped here (the core's per-chunk halving, quarantine landing and known-gap record are
    not reproduced; a day they leave short fails the audit when it lies in the file's trailing
    45 days). `as_of` is part of the cache key and nothing else."""
    core.THROTTLE.wait()
    try:
        rows = fmm.fetch_window(start, end)
    finally:
        core.THROTTLE.mark()
    quarantined = fmm.quarantine_of(rows)
    path = Path(tempfile.mkdtemp(prefix="caiso-flyte-")) / f"fmm_{start}_{end}.csv"
    rows.to_csv(path, index=False)
    print(
        f"[flyte] fetched {start}..{end} as of {as_of}: {len(rows)} rows, "
        f"{len(quarantined)} quarantined"
    )
    return FlyteFile(str(path))


@task
def upsert_fmm(
    base: FlyteDirectory, parts: list[FlyteFile], fetched_at: datetime
) -> FlyteDirectory:
    """A copy of `base` (the whole fmm_lmp directory) with every part upserted into its node
    subdirectory through `fmm.upsert_rows`: year routing, the registry key, the fetch stamp."""
    copy = Path(tempfile.mkdtemp(prefix="caiso-flyte-")) / SOURCE
    shutil.copytree(Path(base.download()), copy)
    node_dir = copy / default_context().node
    for part in parts:
        rows = pd.read_csv(part.download(), dtype={"ts_utc": str})
        stats = fmm.upsert_rows(node_dir, rows, fetched_at=fetched_at)
        print(
            f"[flyte] upsert {Path(part.download()).name}: rows {stats.rows_before}->"
            f"{stats.rows_after} (+{stats.rows_added}, changed {stats.rows_changed})"
        )
    return FlyteDirectory(str(copy))


@task
def check_fmm(raw: FlyteDirectory) -> list[str]:
    """`check_one` on a lake assembled from the artefact. known_gaps.csv is read from the parent
    of the node directory, so a known short day stays a warning here as it does in the Prefect
    flow; the row-count rule compares the artefact with itself, not with the committed file."""
    problems = core.check_one(SOURCE, ctx=_lake_from(raw, committed_datasets=False))
    for problem in problems:
        print(f"[flyte] check {SOURCE}: {problem}")
    return problems


def _run_build(ctx: BuildContext) -> None:
    """`python -m caiso_platform build` against the assembled lake: dbt is a subprocess of a
    subprocess, so the DuckDB lock is released before the summary reads the file."""
    env = dict(
        os.environ,
        CAISO_LAKE_RAW_DIR=str(ctx.lake_raw_dir),
        CAISO_DERIVED_DIR=str(ctx.derived_dir),
        CAISO_DUCKDB_PATH=str(ctx.duckdb_path),
    )
    subprocess.run(
        [sys.executable, "-m", "caiso_platform", "build"], cwd=ctx.repo_root, env=env, check=True
    )


@task
def build_warehouse(raw: FlyteDirectory, problems: list[str]) -> FlyteFile:
    """Refuse a blocking problem, build the warehouse from a temporary lake whose fmm_lmp is the
    artefact and whose other datasets are the committed ones, and return the PnL summary."""
    errors = [p for p in problems if core.is_error(p)]
    if errors:
        raise ValueError(f"{SOURCE} fails its audit: {errors}")
    ctx = _lake_from(raw, committed_datasets=True)
    _run_build(ctx)
    path = summary.write_pnl_summary(
        ctx, title="Platform refresh (Flyte)", check_rows=[summary.check_row(SOURCE, problems)]
    )
    return FlyteFile(str(path))


@task
def plan_refresh(base: FlyteDirectory, today: date, lookback_days: int) -> Window:
    """The refresh window of the artefact: from `refetch_start` (the data-driven start that
    converges every interval to final) to the day after `today`, the registry's request end."""
    ctx = _lake_from(base, committed_datasets=False)
    end = today + timedelta(days=registry.get(SOURCE).end_offset_days)
    start = core.refetch_start(SOURCE, end, lookback_days=lookback_days, ctx=ctx)
    return Window(start=start, end=end, as_of=today)


@task
def kickoff_day(kickoff_time: datetime) -> date:
    """The UTC date of a scheduled kickoff: the `today` of the refresh it starts."""
    return kickoff_time.astimezone(UTC).date() if kickoff_time.tzinfo else kickoff_time.date()


@dynamic
def backfill_wf(
    start: date, end: date, base: FlyteDirectory, today: date, chunk_days: int = CHUNK_DAYS
) -> FlyteDirectory:
    """One `fetch_fmm_window` per `chunk_windows` window of [start, end), then one upsert into a
    copy of `base`. A window whose last day is final by `today` carries the constant `as_of`,
    so a rerun serves it from the cache; a younger window carries `today`."""
    parts = []
    for a, b in core.chunk_windows(start, end, chunk_days):
        closed = b + timedelta(days=schemas.RT_FINAL_AFTER_DAYS) <= today
        as_of = CLOSED_WINDOW_AS_OF if closed else today
        parts.append(fetch_fmm_window(start=a, end=b, as_of=as_of))
    # The stamp's date is what the finality rule reads: a window fetched (or served from the
    # cache) for `today` is confirmed as of today.
    stamp = datetime.combine(today, time(0), tzinfo=UTC)
    return upsert_fmm(base=base, parts=parts, fetched_at=stamp)


@workflow
def refresh_wf(base: FlyteDirectory, today: date, lookback_days: int = 16) -> FlyteFile:
    """The daily refresh: plan the window from the artefact, backfill it, audit the result,
    build the warehouse from it and return the PnL summary."""
    window = plan_refresh(base=base, today=today, lookback_days=lookback_days)
    raw = backfill_wf(start=window.start, end=window.end, base=base, today=today)
    problems = check_fmm(raw=raw)
    return build_warehouse(raw=raw, problems=problems)


@workflow
def scheduled_refresh_wf(
    kickoff_time: datetime, base: FlyteDirectory = COMMITTED_BASE
) -> FlyteFile:
    """`refresh_wf` for the UTC date of the kickoff, on the committed directory by default."""
    return refresh_wf(base=base, today=kickoff_day(kickoff_time=kickoff_time))


refresh_lp = LaunchPlan.get_or_create(
    scheduled_refresh_wf,
    name="caiso_platform_refresh",
    schedule=CronSchedule(schedule="30 21 * * *", kickoff_time_input_arg="kickoff_time"),
)
