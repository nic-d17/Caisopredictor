"""The Prefect platform flows: a daily refresh and a date-parameterised backfill, thin wrappers
around the ingest core (`caiso_platform.ingest.core`) and the build (`caiso_platform.build`).

Two pipelines share files and nothing else. The serving pipeline, `flows.py:caiso_daily_loop`,
issues the forecast every morning; nothing here is imported by it or runs before it. The
platform pipeline runs after the issue window: it ingests what production does not (the platform
sources of the registry), audits every registered source, the nine external caches included,
builds the derived facts, runs `dbt build` as a subprocess and publishes a summary. It never
pushes; a refreshed FMM file is committed by hand.

Tasks run in a plain sequential loop with `return_state=True`, never `.map`: OASIS wants spaced
requests, a task timeout interrupts a blocking call only for a direct call on the main thread,
and a flow that merely waits on futures ends green with failed tasks inside. Every state is
inspected. The flows carry no `timeout_seconds` of their own: Prefect interrupts a call from a
SIGALRM handler that it installs only when none is there yet, and a flow timeout installs one
first, which demotes every task timeout inside it to a watcher thread that lets a hung request
run to its end before the task is marked TimedOut and retried whole. A run is bounded by its
task timeouts instead: the ingest task is cut at 1,200 s and retried once after 60 s, so one
hung OASIS source costs at most 2,460 s, and the scheduled job's `timeout-minutes` (60) is the
outer bound with the audit, the build and the docs in the remainder. The flow ends
`Failed(message=...)` when a required source or the dbt build failed, and `Completed(message=...)`
naming the optional failures and the external-check problems otherwise: never a silent green.
Ingest tasks carry no result cache (a cache hit would skip the file write while reporting
success) and one retry (the request helpers already retry four times inside; OASIS spacing is
the core's throttle, not a concurrency limit).

    make refresh ARGS="[--sources ...] [--end D] [--lookback-days N] [--no-ingest] [--no-build]
                       [--docs] [--soft-ingest]"
    make backfill ARGS="--start D --end D --sources ... [--mode missing|refetch] [--build]"

Both run `python -m caiso_platform.orchestration.prefect_flows` under the Makefile's private
`PREFECT_HOME`; the package's own guard isolates a bare interpreter.
"""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import asdict
from datetime import date

from prefect import flow, get_run_logger, task
from prefect.artifacts import create_table_artifact
from prefect.cache_policies import NO_CACHE
from prefect.states import Completed, Failed, State

from caiso_platform import build as builder  # `build` is a flow parameter below
from caiso_platform.ingest import core, registry
from caiso_platform.orchestration import summary
from caiso_platform.paths import BuildContext, default_context


def _ctx() -> BuildContext:
    return default_context()


class IngestFailed(RuntimeError):
    """An ingest that ended `ok=False`: carries the result so the summary keeps its fields."""

    def __init__(self, result: core.IngestResult):
        super().__init__(f"{result.source}: " + "; ".join(result.problems))
        self.result = result


class CheckFailed(RuntimeError):
    """A platform source whose published file fails the audit; carries the problem list."""

    def __init__(self, name: str, problems: list[str]):
        super().__init__(f"{name}: " + "; ".join(p for p in problems if core.is_error(p)))
        self.problems = problems


def describe(result: core.IngestResult) -> str:
    return (
        f"{result.source} {result.mode} {result.start}..{result.end}: requests={result.requests} "
        f"rows {result.rows_before}->{result.rows_after} (+{result.rows_added}, changed "
        f"{result.rows_changed}, quarantined {result.rows_quarantined}) max_ts={result.max_ts_utc} "
        f"lag_h={result.lag_hours} {'ok' if result.ok else 'FAILED'}"
    )


# -- tasks ------------------------------------------------------------------------------------


@task(
    task_run_name="ingest-{name}",
    retries=1,
    retry_delay_seconds=60,
    timeout_seconds=1200,
    cache_policy=NO_CACHE,
)
def ingest_source(
    name: str, start: date | None, end: date | None, mode: str, lookback_days: int | None
) -> core.IngestResult:
    """One `ingest_one` call: a window of a window source, or the whole table of a snapshot
    source. Fails when the result is not `ok`, so the retry is the whole call (chunks already
    published stay published; `missing` mode skips them, `refetch` re-requests them). The
    timeout interrupts the request (the flow installs no alarm of its own, see the module
    docstring); the core's `finally` blocks still run, so the throttle mark and the stage
    cleanup hold and nothing half-written is published."""
    result = core.ingest_one(name, start, end, mode=mode, lookback_days=lookback_days, ctx=_ctx())
    logger = get_run_logger()
    logger.info(describe(result))
    for problem in result.problems:
        logger.warning("%s: %s", name, problem)
    if not result.ok:
        raise IngestFailed(result)
    return result


@task(task_run_name="check-{name}", timeout_seconds=120, cache_policy=NO_CACHE)
def check_source(name: str) -> list[str]:
    """`check_one` on the published file. A platform source with an error-severity problem fails
    the task; an external source only reports (the forecast loop owns the file, the summary
    carries the problems). Warnings never fail."""
    problems = core.check_one(name, ctx=_ctx())
    logger = get_run_logger()
    for problem in problems:
        logger.warning("check %s: %s", name, problem)
    if registry.get(name).mode != "external" and any(core.is_error(p) for p in problems):
        raise CheckFailed(name, problems)
    return problems


@task(task_run_name="build-facts", timeout_seconds=900, cache_policy=NO_CACHE)
def build_facts() -> list[dict]:
    """The Python fact steps; a full run writes lake/derived/_manifest.json with step timings."""
    return [asdict(r) for r in builder.run_facts(_ctx())]


def _run_results_rows(ctx: BuildContext, rc: int) -> list[dict]:
    """`unique_id, status, failures, execution_time` of every node of the dbt build just run:
    the copy a successful full build leaves under lake/derived/ (`dbt docs generate` overwrites
    dbt's own file afterwards), or dbt's own file after a failed build, which runs no docs."""
    path = ctx.warehouse_dir / "target" / "run_results.json"
    if not rc:
        path = ctx.derived_dir / "run_results_build.json"
    if not path.exists():
        return []
    body = json.loads(path.read_text())
    return [
        {
            "unique_id": r.get("unique_id"),
            "status": r.get("status"),
            "failures": r.get("failures"),
            "execution_time": round(r.get("execution_time") or 0.0, 3),
        }
        for r in body.get("results", [])
    ]


@task(task_run_name="dbt-build", timeout_seconds=1200, cache_policy=NO_CACHE)
def dbt_build(docs: bool = False) -> list[dict]:
    """`dbt build` through `build.dbt_build` (deps if missing, build, run-results copy, docs,
    manifest timings), as a subprocess with cwd = warehouse/ so dbt-duckdb resolves its relative
    paths and releases the DuckDB lock when it exits. The run results become the `dbt-build`
    table artifact; a non-zero exit fails the task naming the failed nodes."""
    ctx = _ctx()
    rc = builder.dbt_build(ctx, docs=docs)
    rows = _run_results_rows(ctx, rc)
    if rows:
        create_table_artifact(
            key="dbt-build", table=rows, description=f"dbt build exit {rc}: {len(rows)} nodes"
        )
    if rc:
        failed = [r["unique_id"] for r in rows if r["status"] in ("error", "fail", "runtime error")]
        raise RuntimeError(f"dbt build exit {rc}: {failed or 'see the dbt log'}")
    return rows


@task(task_run_name="dbt-source-freshness", cache_policy=NO_CACHE)
def dbt_source_freshness() -> int:
    """`dbt source freshness`: a warn-only report that never fails the flow."""
    try:
        return builder.run_dbt(["source", "freshness"], _ctx())
    except Exception as exc:  # noqa: BLE001 - reported, never raised: freshness is advisory
        get_run_logger().warning("dbt source freshness did not run: %s", exc)
        return -1


@task(task_run_name="publish-summary", cache_policy=NO_CACHE)
def publish_summary(
    ingest_rows: list[dict], check_rows: list[dict], warnings: list[str] = ()
) -> dict:
    """Write lake/derived/exports/ingest_summary.json and pnl_summary.md and attach the
    `ingest-summary` table artifact."""
    ctx = _ctx()
    paths = {
        "ingest_summary": str(summary.write_ingest_summary(ingest_rows, check_rows, ctx)),
        "pnl_summary": str(
            summary.write_pnl_summary(
                ctx, ingest_rows=ingest_rows, check_rows=check_rows, warnings=list(warnings)
            )
        ),
    }
    table = [
        {
            "source": row["source"],
            "mode": row.get("mode"),
            "ok": row.get("ok"),
            "requests": row.get("requests"),
            "rows_added": row.get("rows_added"),
            "rows_changed": row.get("rows_changed"),
            "rows_quarantined": row.get("rows_quarantined"),
            "max_ts_utc": row.get("max_ts_utc"),
            "lag_hours": row.get("lag_hours"),
            "problems": "; ".join(row.get("problems", []) + row.get("check_problems", [])),
        }
        for row in summary.merge_rows(ingest_rows, check_rows)
    ]
    create_table_artifact(key="ingest-summary", table=table, description="one row per source")
    return paths


# -- flows ------------------------------------------------------------------------------------


def platform_sources(names: list[str] | None) -> list[str]:
    """The platform sources a refresh ingests, in the order given (default: all four). An
    unknown or external name is refused here, before any task runs."""
    if names is None:
        return list(registry.PLATFORM_SOURCES)
    bad = [n for n in names if n not in registry.PLATFORM_SOURCES]
    if bad:
        raise ValueError(
            f"not a platform source: {bad}; choose from {list(registry.PLATFORM_SOURCES)} "
            "(the external caches are checked, never ingested)"
        )
    return list(names)


def window_sources(names: list[str] | None) -> list[str]:
    """The window sources a backfill walks; a snapshot, external or unknown name is refused."""
    if not names:
        raise ValueError("a backfill needs at least one window source")
    bad = [n for n in names if n not in registry.SOURCES or registry.SOURCES[n].mode != "window"]
    if bad:
        windows = [n for n, s in registry.SOURCES.items() if s.mode == "window"]
        raise ValueError(f"not a window source: {bad}; choose from {windows}")
    return list(names)


class _Run:
    """What one flow run accumulates (the rows of the summary and the verdict on every task),
    and the terminal state they add up to."""

    def __init__(self):
        self.ingest_rows: list[dict] = []
        self.check_rows: list[dict] = []
        self.failed_required: list[str] = []
        self.failed_optional: list[str] = []
        self.external_problems: list[str] = []
        self.build_failure: str | None = None
        self.facts: list[dict] = []
        self.dbt: list[dict] = []
        self.built = False
        self.freshness_rc: int | None = None
        self.exports: dict = {}

    @staticmethod
    def _failure(state: State):
        return state.result(raise_on_failure=False)

    def record_ingest(self, name: str, state: State) -> bool:
        """Returns whether the task completed."""
        if state.is_completed():
            self.ingest_rows.append(summary.ingest_row(state.result()))
            return True
        failure = self._failure(state)
        if isinstance(failure, IngestFailed):
            self.ingest_rows.append(summary.ingest_row(failure.result))
        else:
            self.ingest_rows.append(summary.failure_row(name, f"{state.name}: {state.message}"))
        self._failed(name)
        return False

    def record_check(self, name: str, state: State) -> None:
        if state.is_completed():
            problems = state.result()
        else:
            failure = self._failure(state)
            problems = failure.problems if isinstance(failure, CheckFailed) else [str(failure)]
        row = summary.check_row(name, problems)
        self.check_rows.append(row)
        if registry.get(name).mode == "external":
            if problems:
                self.external_problems.append(name)
        elif not row["ok"]:
            self._failed(name)

    def _failed(self, name: str) -> None:
        bucket = self.failed_required if registry.get(name).required else self.failed_optional
        if name not in bucket:
            bucket.append(name)

    def build(self, docs: bool) -> None:
        """Facts, then dbt, then the freshness report; a failed step stops the sequence."""
        state = build_facts(return_state=True)
        if not state.is_completed():
            self.build_failure = f"build-facts {state.name}: {state.message}"
            return
        self.facts = state.result()
        state = dbt_build(docs, return_state=True)
        if not state.is_completed():
            self.build_failure = f"dbt-build {state.name}: {state.message}"
            return
        self.dbt = state.result()
        self.built = True
        self.freshness_rc = dbt_source_freshness()

    @property
    def warnings(self) -> list[str]:
        notes = []
        if self.failed_required:
            notes.append(f"required source(s) failed: {self.failed_required}")
        if self.failed_optional:
            notes.append(f"optional source(s) failed: {self.failed_optional}")
        if self.external_problems:
            notes.append(f"external check problems: {self.external_problems}")
        if self.build_failure:
            notes.append(self.build_failure)
        return notes

    def publish(self) -> None:
        self.exports = publish_summary(self.ingest_rows, self.check_rows, self.warnings)

    def as_dict(self, message: str) -> dict:
        return {
            "message": message,
            "ingest": self.ingest_rows,
            "checks": self.check_rows,
            "facts": self.facts,
            "dbt": self.dbt,
            "built": self.built,
            "freshness_rc": self.freshness_rc,
            "exports": self.exports,
        }

    def final_state(self, *, soft_ingest: bool, summary_line: str) -> State:
        hard, soft = [], []
        if self.failed_required:
            text = f"required source(s) failed: {self.failed_required}"
            (soft if soft_ingest else hard).append(text + (" (soft)" if soft_ingest else ""))
        if self.failed_optional:
            soft.append(f"optional source(s) failed: {self.failed_optional}")
        if self.external_problems:
            soft.append(f"external check problems: {self.external_problems}")
        if self.build_failure:
            hard.append(self.build_failure)
        message = "; ".join(hard + soft) or summary_line
        if hard:
            return Failed(message=message, data=self.as_dict(message))
        if soft:
            return Completed(
                message=message, name="CompletedWithWarnings", data=self.as_dict(message)
            )
        return Completed(message=message, data=self.as_dict(message))


@flow(name="platform-refresh", log_prints=True)  # no flow timeout: it would disarm the tasks'
def platform_refresh(
    end: date | None = None,
    lookback_days: int | None = None,
    sources: list[str] | None = None,
    ingest: bool = True,
    build: bool = True,
    docs: bool = False,
    soft_ingest: bool = False,
) -> dict:
    """The daily refresh. Window sources are refetched from `refetch_start` (the data-driven
    start that converges every interval to final) to `end` (default: the current UTC day plus
    the source's offset); the snapshot source is replaced whole. Then every registered source is
    audited, the facts and dbt run, and the summary is published. A required source that fails
    stops the build and fails the flow, unless `soft_ingest` (the scheduled read-only job, where
    a flaky OASIS must not paint the day red): the build then proceeds on the committed data and
    the summary carries the warning. A dbt failure always fails the flow."""
    names = platform_sources(sources)
    run = _Run()
    if ingest:
        for name in names:
            if registry.get(name).mode == "window":
                state = ingest_source(name, None, end, "refetch", lookback_days, return_state=True)
            else:
                state = ingest_source(name, None, None, "missing", None, return_state=True)
            run.record_ingest(name, state)
    for name in registry.SOURCES:
        run.record_check(name, check_source(name, return_state=True))
    if build and (soft_ingest or not run.failed_required):
        run.build(docs)
    run.publish()
    line = (
        f"ingested {len(run.ingest_rows)} source(s), checked {len(run.check_rows)}, "
        f"build {'ok' if run.built else 'skipped'}"
    )
    return run.final_state(soft_ingest=soft_ingest, summary_line=line)


@flow(name="platform-backfill", log_prints=True)  # no flow timeout: it would disarm the tasks'
def platform_backfill(
    start: date, end: date, sources: list[str], mode: str = "missing", build: bool = False
) -> dict:
    """A date-parameterised backfill of window sources: one `ingest_source` task run per
    `chunk_windows` window of [start, end) (visible progress, the natural retry unit), `mode`
    as given. A window that fails stops that source (the core stops at a failed chunk for the
    same reason: a rerun in `missing` mode picks up where it left off at no cost) and the next
    source still runs. With `build`, the build tasks and the summary follow."""
    names = window_sources(sources)
    if mode not in ("missing", "refetch"):
        raise ValueError(f"mode must be 'missing' or 'refetch', got {mode!r}")
    if end <= start:
        raise ValueError(f"end {end} must be after start {start}")
    run = _Run()
    windowed = ingest_source.with_options(task_run_name="ingest-{name}-{start}")
    for name in names:
        for a, b in core.chunk_windows(start, end, registry.get(name).chunk_days):
            state = windowed(name, a, b, mode, None, return_state=True)
            if not run.record_ingest(name, state):
                break
    if build:
        run.build(docs=False)
        run.publish()
    requests = sum(r.get("requests") or 0 for r in run.ingest_rows)
    line = f"{len(run.ingest_rows)} window(s) over {names}, {requests} request(s)"
    return run.final_state(soft_ingest=False, summary_line=line)


# -- command line -----------------------------------------------------------------------------


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="python -m caiso_platform.orchestration.prefect_flows",
        description="run the platform flows against the local Prefect API",
    )
    sub = p.add_subparsers(dest="command", required=True)
    r = sub.add_parser("refresh", help="ingest platform sources, audit every source, build")
    r.add_argument("--sources", nargs="+", default=None, metavar="NAME")
    r.add_argument("--end", type=date.fromisoformat, default=None, help="UTC date, exclusive")
    r.add_argument("--lookback-days", type=int, default=None, help="refetch floor")
    r.add_argument("--no-ingest", action="store_true", help="audit and build only")
    r.add_argument("--no-build", action="store_true", help="ingest and audit only")
    r.add_argument("--docs", action="store_true", help="also generate the static dbt docs")
    r.add_argument(
        "--soft-ingest",
        action="store_true",
        help="a failed required source is a warning; the build proceeds on committed data",
    )
    b = sub.add_parser("backfill", help="one ingest task per chunk window of [start, end)")
    b.add_argument("--start", type=date.fromisoformat, required=True, help="UTC date, inclusive")
    b.add_argument("--end", type=date.fromisoformat, required=True, help="UTC date, exclusive")
    b.add_argument("--sources", nargs="+", required=True, metavar="NAME")
    b.add_argument("--mode", choices=["missing", "refetch"], default="missing")
    b.add_argument("--build", action="store_true", help="build the warehouse afterwards")
    return p


def main(argv: list[str] | None = None) -> int:
    a = _parser().parse_args(argv)
    try:
        if a.command == "refresh":
            platform_sources(a.sources)
            state = platform_refresh(
                end=a.end,
                lookback_days=a.lookback_days,
                sources=a.sources,
                ingest=not a.no_ingest,
                build=not a.no_build,
                docs=a.docs,
                soft_ingest=a.soft_ingest,
                return_state=True,
            )
        else:
            window_sources(a.sources)
            state = platform_backfill(
                start=a.start,
                end=a.end,
                sources=a.sources,
                mode=a.mode,
                build=a.build,
                return_state=True,
            )
    except ValueError as exc:
        print(f"{a.command}: {exc}", file=sys.stderr)
        return 2
    print(f"[{a.command}] {state.name}: {state.message}", flush=True)
    return 0 if state.is_completed() else 1


if __name__ == "__main__":
    sys.exit(main())
