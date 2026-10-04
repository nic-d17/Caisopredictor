"""The ingest core: windowed, idempotent backfills with write-audit-publish per chunk, snapshot
replacement, and the data-quality audit of every registered source. No orchestrator imports;
the Prefect flows and the Flyte tasks wrap these functions and exchange files.

Write-audit-publish. Every chunk is fetched into a staged copy of the dataset under
lake/derived/_stage/<run_id>/, audited there with `check_one`, and moved into place only when the
audit found no error. A failed audit, an exception or a timeout therefore leaves the published
files exactly as the previous chunk left them, and progress persists across a backfill that does
not finish: a rerun fetches only what is still missing.

Finality. CAISO can correct a real-time price for five business days. A row is final when the
UTC date of its last fetch is at least RT_FINAL_AFTER_DAYS (14, which covers five business days
across a holiday cluster) after the UTC date of the interval, in SQL and here alike;
`refetch_start` turns that rule into the start of a refetch, so refetch runs converge to final
whatever their cadence. A `missing` run skips every chunk whose days are all present, provisional
or not, so it is never the refresh.
"""

from __future__ import annotations

import filecmp
import importlib
import os
import re
import shutil
import time
import uuid
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pandas as pd

from caiso_platform import estimator_api as est
from caiso_platform import schemas
from caiso_platform.ingest import fmm, registry
from caiso_platform.ingest.registry import SourceSpec
from caiso_platform.io import UpsertStats, atomic_write_csv, upsert_csv
from caiso_platform.paths import BuildContext, default_context
from caiso_platform.seeds import read_seed
from caiso_platform.timeutil import MARKET_TZ

TRAILING_GRID_DAYS = 45  # the audit checks the time grid of the newest 45 days
OUTAGE_WINDOW_DAYS = 30  # outages: report days allowed to be missing in the trailing 30
OUTAGE_MAX_MISSING = 2
QUARANTINE_MAX_SHARE = 0.01  # a chunk with more quarantined intervals than this is refused
ROWS_PER_DAY = {"15min": 96, "1h": 24, "1D": 1}
KNOWN_GAPS = schemas.RAW["fmm_known_gaps"]
TS_PATTERN = re.compile(r"^\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2}(\.\d+)?(\+00:00|Z)$")


@dataclass
class IngestResult:
    source: str
    mode: str
    start: str | None
    end: str | None
    rows_before: int
    rows_after: int
    rows_added: int
    rows_changed: int
    rows_quarantined: int
    max_ts_utc: str | None
    lag_hours: float | None
    requests: int
    problems: list[str] = field(default_factory=list)
    ok: bool = True


def is_error(problem: str) -> bool:
    return not problem.startswith("warn: ")


def chunk_windows(start: date, end: date, chunk_days: int) -> list[tuple[date, date]]:
    """Half-open [a, b) windows of at most chunk_days covering [start, end); the last is short."""
    if chunk_days < 1:
        raise ValueError(f"chunk_days must be at least 1, got {chunk_days}")
    out = []
    a = start
    while a < end:
        b = min(a + timedelta(days=chunk_days), end)
        out.append((a, b))
        a = b
    return out


class OasisThrottle:
    """At least `min_seconds` between the end of one OASIS request and the start of the next, in
    this process and across sources. The forecaster's fetchers sleep only between chunks of one
    dataset; this keeps consecutive datasets apart too, and lives here so `predict` gains no
    delay."""

    def __init__(
        self,
        min_seconds: float = est.OASIS_SLEEP_SECONDS,
        *,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ):
        self.min_seconds = float(min_seconds)
        self._clock = clock
        self._sleep = sleep
        self._last: float | None = None

    def wait(self, sleep: Callable[[float], None] | None = None) -> None:
        """Sleep until min_seconds have passed since the last mark(); call before a request."""
        if self._last is None:
            return
        remaining = self.min_seconds - (self._clock() - self._last)
        if remaining > 0:
            (sleep or self._sleep)(remaining)

    def mark(self) -> None:
        """Call right after an OASIS request returns."""
        self._last = self._clock()


THROTTLE = OasisThrottle()


def _resolve(dotted: str):
    module, _, attr = dotted.partition(":")
    return getattr(importlib.import_module(module), attr)


def _utc_now(now: datetime | None) -> datetime:
    if now is None:
        return datetime.now(UTC)
    return now.replace(tzinfo=UTC) if now.tzinfo is None else now.astimezone(UTC)


def source_path(spec: SourceSpec, ctx: BuildContext) -> Path:
    """Where the registry puts a source: a file, or the node directory of a year-partitioned one."""
    root = ctx.data_dir if spec.mode == "external" else ctx.lake_raw_dir
    return root / spec.path.format(node=ctx.node)


def _known_gaps_path(node_dir: Path) -> Path:
    return node_dir.parent / "known_gaps.csv"


def _read_known_gaps(node_dir: Path) -> pd.DataFrame:
    path = _known_gaps_path(node_dir)
    if not path.exists():
        return pd.DataFrame(columns=list(KNOWN_GAPS.columns))
    return pd.read_csv(path, dtype=str)


def _known_gap_dates(node_dir: Path, node: str) -> set[date]:
    gaps = _read_known_gaps(node_dir)
    return {date.fromisoformat(d) for d in gaps.loc[gaps["node"] == node, "utc_date"]}


def _prune_known_gaps(node_dir: Path, node: str, counts: dict[date, int]) -> set[date]:
    """Drop the known gaps of this node that the file now holds complete; returns the rest."""
    gaps = _read_known_gaps(node_dir)
    if gaps.empty:
        return set()
    filled = gaps["node"].eq(node) & gaps["utc_date"].map(
        lambda d: counts.get(date.fromisoformat(d), 0) == ROWS_PER_DAY["15min"]
    )
    if filled.any():
        atomic_write_csv(gaps[~filled].reset_index(drop=True), _known_gaps_path(node_dir))
    kept = gaps[~filled]
    return {date.fromisoformat(d) for d in kept.loc[kept["node"] == node, "utc_date"]}


def _record_known_gap(node_dir: Path, node: str, day: date, n: int, now: datetime) -> None:
    row = pd.DataFrame(
        {
            "node": [node],
            "utc_date": [day.isoformat()],
            "n_intervals": [n],
            "recorded_at_utc": [now.strftime(fmm.TS_FORMAT)],
        }
    )
    upsert_csv(_known_gaps_path(node_dir), row, KNOWN_GAPS.key)


def _read_table(spec: SourceSpec, path: Path, *, columns=None) -> pd.DataFrame | None:
    """The rows of a source as strings in the key columns; None when nothing is on disk."""
    if spec.partition == "year":
        return fmm.read_rows(path) if fmm.year_files(path) else None
    if not path.is_file() or path.stat().st_size == 0:
        return None
    return pd.read_csv(path, dtype={k: str for k in spec.key}, usecols=columns)


def _parse_ts(values: pd.Series) -> pd.Series:
    return pd.to_datetime(values, utc=True, errors="coerce", format="ISO8601")


def _utc_dates(ts: pd.Series) -> pd.Series:
    return pd.Series(ts.dt.tz_convert("UTC").dt.date.to_numpy(), index=ts.index)


def _expected_groups(spec: SourceSpec, ctx: BuildContext) -> list[tuple]:
    """The group values a window source must cover: the portfolio sites of its technology."""
    if spec.group_columns != ("site",):
        return [()]
    kind = {"resource_wx_solar": "solar", "resource_wx_wind": "wind"}[spec.name]
    seed = read_seed("supply_resources", ctx)
    return [(s,) for s in sorted(set(seed.loc[seed["technology"] == kind, "site"]))]


def _day_counts(spec: SourceSpec, table: pd.DataFrame | None) -> dict[tuple, dict[date, int]]:
    """Rows per group (a tuple of the group column values, `()` without groups) and UTC date."""
    if table is None or table.empty:
        return {}
    frame = pd.DataFrame({"day": _utc_dates(_parse_ts(table[spec.time_column])).to_numpy()})
    for col in spec.group_columns:
        frame[col] = table[col].to_numpy()
    out: dict[tuple, dict[date, int]] = {}
    for key, n in frame.groupby(["day", *spec.group_columns], sort=False).size().items():
        day, *group = key if isinstance(key, tuple) else (key,)
        out.setdefault(tuple(group), {})[day] = int(n)
    return out


def _complete_days(a: date, b: date, today: date) -> list[date]:
    """The UTC days of [a, b) that are complete: every day before the current one."""
    return [a + timedelta(days=i) for i in range((b - a).days) if a + timedelta(days=i) < today]


def _chunk_is_complete(
    spec: SourceSpec,
    a: date,
    b: date,
    today: date,
    counts: dict[tuple, dict[date, int]],
    groups: list[tuple],
    known: set[date],
) -> bool:
    per_day = ROWS_PER_DAY[spec.step]
    for day in _complete_days(a, b, today):
        if day in known:
            continue
        for group in groups:
            if counts.get(group, {}).get(day, 0) != per_day:
                return False
    return True


def refetch_start(
    name: str,
    end: date,
    *,
    lookback_days: int | None = None,
    ctx: BuildContext | None = None,
    now: datetime | None = None,
) -> date:
    """Where a refetch without an explicit start begins: the earliest of (a) the first UTC date
    that still holds a provisional row, (b) the first UTC date after the file's last complete
    day, (c) `end - lookback_days` (default RT_FINAL_AFTER_DAYS + 2). Driven by the data, so
    refreshes weeks apart and a daily job both converge. `default_start` for an empty file; a
    file without a fetch stamp (the weather files) uses (b) and (c) only."""
    spec = registry.get(name)
    if spec.mode != "window":
        raise ValueError(f"{name} is a {spec.mode} source; refetch_start applies to window sources")
    ctx = ctx or default_context()
    lookback = schemas.RT_FINAL_AFTER_DAYS + 2 if lookback_days is None else lookback_days
    table = _read_table(spec, source_path(spec, ctx))
    if table is None or table.empty:
        return spec.default_start
    candidates = [end - timedelta(days=lookback)]
    ts = _parse_ts(table[spec.time_column])
    days = _utc_dates(ts)
    counts = _day_counts(spec, table)
    groups = _expected_groups(spec, ctx)
    complete = [
        d
        for d in sorted(set(days))
        if all(counts.get(g, {}).get(d, 0) == ROWS_PER_DAY[spec.step] for g in groups)
    ]
    candidates.append(complete[-1] + timedelta(days=1) if complete else days.min())
    if "fetched_at_utc" in table.columns:
        fetched = _utc_dates(_parse_ts(table["fetched_at_utc"]))
        final_after = pd.to_timedelta(schemas.RT_FINAL_AFTER_DAYS, unit="D")
        provisional = pd.to_datetime(fetched) < pd.to_datetime(days) + final_after
        if provisional.any():
            candidates.append(days[provisional].min())
    start = min(candidates)
    return max(start, spec.default_start) if spec.default_start else start


def _is_error_document(exc: Exception) -> bool:
    """Whether a request failed on an XML error document, whatever its code. The request
    function raises with the document's first 400 bytes, which end inside the disclaimer before
    `ERR_CODE`, so ERR 1000 ("No data returned for the specified selection": the range is before
    the retention edge) reads the same as a timeout or a system error. Only the position of the
    chunk tells them apart (`_at_retention_edge`)."""
    text = str(exc)
    return "error document" in text or "No data returned" in text


def _at_retention_edge(a: date, b: date, forward: bool, start: date, held: dict[date, int]) -> bool:
    """Whether an error document for the one-day chunk [a, b) is read as the retention edge:
    the walk is backward, the day is the requested start, and nothing the file holds (the
    published rows plus what this run landed) is older than b. Any other position is an outage:
    a forward chunk is newer than the file, a day inside the file's range was published once,
    and a day inside the requested range that is not its start has older days still to walk.
    An outage at exactly the edge position is indistinguishable by position."""
    return not forward and a == start and (not held or b <= min(held))


class _Run:
    """The state of one ingest_one call: the stage, the counters, the problems."""

    def __init__(self, spec: SourceSpec, ctx: BuildContext, now: datetime, run_id: str):
        self.spec = spec
        self.ctx = ctx
        self.now = now
        self.today = now.date()
        self.published = source_path(spec, ctx)
        self.stage_root = ctx.derived_dir / "_stage" / run_id
        self.staged = self.stage_root / spec.path.format(node=ctx.node)
        self.quarantine_path = ctx.derived_dir / "_quarantine" / f"{spec.name}_{run_id}.csv"
        self.quarantined: list[pd.DataFrame] = []
        self.problems: list[str] = []
        self.audit_warnings: list[str] = []  # of the last audit: earlier states are transient
        self.requests = 0
        self.added = 0
        self.changed = 0

    # -- staging ------------------------------------------------------------------------------

    def stage(self) -> None:
        """Copy the published dataset into the stage (an empty stage when nothing is published)."""
        self.stage_root.mkdir(parents=True, exist_ok=True)
        if self.spec.partition == "year":
            if self.published.is_dir():
                shutil.copytree(self.published, self.staged, dirs_exist_ok=True)
            else:
                self.staged.mkdir(parents=True, exist_ok=True)
            gaps = _known_gaps_path(self.published)
            if gaps.exists():
                shutil.copy2(gaps, _known_gaps_path(self.staged))
        else:
            self.staged.parent.mkdir(parents=True, exist_ok=True)
            if self.published.is_file():
                shutil.copy2(self.published, self.staged)

    def _pairs(self) -> list[tuple[Path, Path]]:
        """(staged, published) file pairs."""
        if self.spec.partition == "year":
            pairs = [(p, self.published / p.name) for p in fmm.year_files(self.staged)]
            gaps = _known_gaps_path(self.staged)
            if gaps.exists():
                pairs.append((gaps, _known_gaps_path(self.published)))
            return pairs
        return [(self.staged, self.published)]

    def promote(self) -> None:
        """Move the audited stage into place, one atomic replace per file that changed."""
        for staged, published in self._pairs():
            if published.exists() and filecmp.cmp(staged, published, shallow=False):
                continue
            published.parent.mkdir(parents=True, exist_ok=True)
            tmp = published.with_name(published.name + ".tmp")
            shutil.copy2(staged, tmp)
            os.replace(tmp, published)

    def cleanup(self) -> None:
        shutil.rmtree(self.stage_root, ignore_errors=True)

    # -- one chunk ----------------------------------------------------------------------------

    def fetch(self, a: date, b: date, sleep) -> tuple[pd.DataFrame, pd.DataFrame]:
        fetcher = _resolve(self.spec.fetcher)
        self.requests += 1
        if self.spec.host == "oasis":
            THROTTLE.wait(sleep=sleep)
            try:
                rows = fetcher(a, b, node=self.ctx.node)
            finally:
                THROTTLE.mark()
        else:
            rows = fetcher(a, b)
        quarantined = fmm.quarantine_of(rows)
        rows.attrs.clear()
        return rows, quarantined

    def observed_in_complete_days(self, a: date, b: date, *frames: pd.DataFrame) -> int:
        complete = set(_complete_days(a, b, self.today))
        keys = pd.concat([f[list(self.spec.key)] for f in frames]).drop_duplicates()
        if keys.empty:
            return 0
        days = _utc_dates(_parse_ts(keys[self.spec.time_column]))
        return int(days.isin(complete).sum())

    def rows_per_day(self, rows: pd.DataFrame) -> int:
        n_groups = 1
        if self.spec.group_columns:
            n_groups = max(1, len(rows[list(self.spec.group_columns)].drop_duplicates()))
        return ROWS_PER_DAY[self.spec.step] * n_groups

    def expected_in_complete_days(self, a: date, b: date, rows: pd.DataFrame) -> int:
        return self.rows_per_day(rows) * len(_complete_days(a, b, self.today))

    def land_quarantine(self, quarantined: pd.DataFrame) -> None:
        if quarantined.empty:
            return
        self.quarantined.append(quarantined)
        atomic_write_csv(pd.concat(self.quarantined, ignore_index=True), self.quarantine_path)

    def upsert(self, rows: pd.DataFrame) -> UpsertStats:
        if self.spec.partition == "year":
            return fmm.upsert_rows(self.staged, rows, fetched_at=self.now)
        compare = list(self.spec.value_columns)
        return upsert_csv(self.staged, rows, self.spec.key, compare=compare)

    def audit(self, window: tuple[date, date] | None = None) -> list[str]:
        return check_one(
            self.spec.name, path=self.staged, ctx=self.ctx, now=self.now, window=window
        )

    def table(self) -> pd.DataFrame | None:
        return _read_table(self.spec, self.staged)


def _ordered(
    spec: SourceSpec, windows: list[tuple[date, date]], table: pd.DataFrame | None
) -> list[tuple[date, date, bool]]:
    """The order chunks are fetched in, as (a, b, forward). FMM history is fetched newest first
    so the chunks that matter most land first and progress persists; but a chunk that touches or
    follows the file's last day is fetched oldest first, so the file grows contiguously at its
    tail and a run that stops early leaves no hole between the old tail and the newest chunk.
    Other sources go oldest first throughout."""
    if spec.host != "oasis":
        return [(a, b, True) for a, b in windows]
    tail = None
    if table is not None and not table.empty:
        tail = _utc_dates(_parse_ts(table[spec.time_column])).max()
    later = sorted(w for w in windows if tail is not None and w[1] > tail)
    earlier = sorted((w for w in windows if tail is None or w[1] <= tail), reverse=True)
    return [(a, b, True) for a, b in later] + [(a, b, False) for a, b in earlier]


class _ChunkSize:
    """The request length in days. A chunk that raises or comes back short is halved (25, 12,
    6, 3, 1) and retried until the walk localizes the defect. A shortfall of less than a day is a
    data gap (a short day, recorded once found), not a limit of OASIS, so the size goes back to
    what it was once the short day is judged or the walk leaves the halved chunk; otherwise one
    short day would turn the rest of a backfill into one-day requests. The size stays reduced
    when a larger request raised (OASIS refuses a range beyond its limit with an error document)
    or came back a whole day short or more (a report that silently returns data only up to its
    range limit): every later chunk of that length would fail the same way."""

    def __init__(self, days: int, name: str):
        self.days = days
        self._name = name
        self._halved: tuple[date, date] | None = None  # the chunk the cascade began on
        self._before = days  # the size before the cascade
        self._limit = False  # the cascade met a range limit, not a gap

    def halve(self, a: date, b: date, *, range_limit: bool) -> None:
        """Half the size, and never more than half of [a, b), so the retry always splits it
        instead of repeating the same request."""
        if self._halved is None:
            self._halved, self._before = (a, b), self.days
        self._limit = self._limit or range_limit
        self.days = max(1, min(self.days // 2, (b - a).days // 2))
        _log(f"{self._name}: chunk size now {self.days} d, retrying {a}..{b}")

    def leaving(self, a: date, b: date) -> bool:
        """Whether the chunk [a, b) lies outside the chunk being halved."""
        return self._halved is not None and not (self._halved[0] <= a and b <= self._halved[1])

    def settle(self) -> None:
        """End the cascade: the size goes back unless the cascade met a range limit."""
        if self._halved is None:
            return
        if not self._limit and self.days != self._before:
            self.days = self._before
            _log(f"{self._name}: chunk size back to {self.days} d")
        self._halved, self._limit = None, False


def _log(message: str) -> None:
    print(f"[ingest] {message}", flush=True)


def _window_ingest(
    run: _Run,
    start: date,
    end: date,
    mode: str,
    promote: bool,
    sleep: Callable[[float], None],
) -> IngestResult:
    spec = run.spec
    before_table = _read_table(spec, run.published)
    rows_before = 0 if before_table is None else len(before_table)
    size = _ChunkSize(spec.chunk_days, spec.name)
    pending = deque(_ordered(spec, chunk_windows(start, end, size.days), before_table))
    attempts: dict[tuple[date, date], int] = {}
    groups = _expected_groups(spec, run.ctx)
    known = _known_gap_dates(run.staged, run.ctx.node) if spec.partition == "year" else set()
    counts = _day_counts(spec, run.table())
    ok = True

    while pending:
        a, b, forward = pending.popleft()
        if size.leaving(a, b):
            size.settle()
        if (b - a).days > size.days:
            parts = [(x, y, forward) for x, y in chunk_windows(a, b, size.days)]
            pending.extendleft(reversed(parts) if forward else parts)
            continue
        if mode == "missing" and _chunk_is_complete(spec, a, b, run.today, counts, groups, known):
            continue
        attempts[(a, b)] = attempts.get((a, b), 0) + 1
        label = f"chunk {a}..{b}"
        try:
            rows, quarantined = run.fetch(a, b, sleep)
            observed = run.observed_in_complete_days(a, b, rows, quarantined)
            expected = run.expected_in_complete_days(a, b, rows)
            short = observed < expected
        except Exception as exc:  # noqa: BLE001 - every failure of a chunk is handled the same way
            _log(f"{spec.name} {label}: {exc}")
            if (b - a).days > 1:
                size.halve(a, b, range_limit=True)
                pending.appendleft((a, b, forward))
                continue
            error_document = _is_error_document(exc)
            if (
                error_document
                and spec.partition == "year"
                and _at_retention_edge(a, b, forward, start, counts.get((), {}))
            ):
                _record_known_gap(run.staged, run.ctx.node, a, 0, run.now)
                if promote:
                    run.promote()
                run.problems.append(
                    f"warn: no data for {a}: OASIS error document at the requested start "
                    "(retention edge or outage); recorded as a known gap"
                )
                break
            if attempts[(a, b)] < 2:
                pending.appendleft((a, b, forward))
                continue
            hint = ""
            if error_document and not forward:
                hint = " (retention edge or outage; a backfill ends at the edge at its start only)"
            run.problems.append(f"{label}: {exc}{hint}")
            ok = False
            break

        _log(
            f"{spec.name} {label} ({(b - a).days} d): {len(rows)} rows, "
            f"{len(quarantined)} quarantined, {observed} of {expected} expected on complete days"
        )
        if short and (b - a).days > 1:
            size.halve(a, b, range_limit=expected - observed >= run.rows_per_day(rows))
            pending.appendleft((a, b, forward))
            continue
        if short:
            # The shortfall is localized to one day; the retry is one day whatever the size.
            size.settle()
            if attempts[(a, b)] < 2:
                pending.appendleft((a, b, forward))
                continue
        run.land_quarantine(quarantined)
        n_total = len(rows) + len(quarantined)
        if quarantined.shape[0] and quarantined.shape[0] > QUARANTINE_MAX_SHARE * n_total:
            run.problems.append(
                f"{label}: {len(quarantined)} of {n_total} intervals quarantined (more than 1%)"
            )
            ok = False
            break
        if len(quarantined):
            run.problems.append(f"warn: quarantined n={len(quarantined)} ({label})")
        if spec.partition == "year" and (short or len(quarantined)):
            # A complete day the file will hold short, because OASIS returned it short after
            # the retry or because intervals were quarantined, is recorded so that `missing`
            # mode stops asking for it; a refetch that completes the day removes the record.
            for day in _complete_days(a, b, run.today):
                n = run.observed_in_complete_days(day, day + timedelta(days=1), rows)
                if n < ROWS_PER_DAY[spec.step]:
                    _record_known_gap(run.staged, run.ctx.node, day, n, run.now)
                    known.add(day)
                    run.problems.append(f"warn: short day {day} n={n}")
        elif short:
            run.problems.append(f"warn: short {label}: {observed} of {expected} expected rows")
        try:
            stats = run.upsert(rows)
            counts = _day_counts(spec, run.table())
            if spec.partition == "year":
                known = _prune_known_gaps(run.staged, run.ctx.node, counts.get((), {}))
            problems = run.audit(window=(a, b))
        except Exception as exc:  # noqa: BLE001 - reported, never raised past the published files
            run.problems.append(f"{label}: {exc}")
            ok = False
            break
        errors = [p for p in problems if is_error(p)]
        run.audit_warnings = [p for p in problems if not is_error(p)]
        if errors:
            run.problems.extend(f"{label}: {p}" for p in errors)
            ok = False
            break
        if promote:
            run.promote()
        run.added += stats.rows_added
        run.changed += stats.rows_changed

    final = run.table() if (promote is False and ok) else _read_table(spec, run.published)
    return _result(run, mode, start, end, rows_before, final, ok)


def _result(run: _Run, mode, start, end, rows_before, table, ok) -> IngestResult:
    rows_after = 0 if table is None else len(table)
    max_ts = lag = None
    if table is not None and not table.empty and run.spec.time_column:
        ts = _parse_ts(table[run.spec.time_column]).max()
        if pd.notna(ts):
            max_ts = ts.strftime(fmm.TS_FORMAT)
            lag = round((run.now - ts.to_pydatetime()).total_seconds() / 3600, 2)
    quarantined = sum(len(q) for q in run.quarantined)
    problems = run.problems + [w for w in run.audit_warnings if w not in run.problems]
    return IngestResult(
        source=run.spec.name,
        mode=mode,
        start=start.isoformat() if start else None,
        end=end.isoformat() if end else None,
        rows_before=rows_before,
        rows_after=rows_after,
        rows_added=run.added,
        rows_changed=run.changed,
        rows_quarantined=quarantined,
        max_ts_utc=max_ts,
        lag_hours=lag,
        requests=run.requests,
        problems=problems,
        ok=ok and not any(is_error(p) for p in problems),
    )


def _snapshot_ingest(run: _Run, promote: bool) -> IngestResult:
    spec = run.spec
    before = _read_table(spec, run.published)
    rows_before = 0 if before is None else len(before)
    ok = True
    try:
        run.requests += 1
        rows = _resolve(spec.fetcher)()
        rows = rows[list(spec.columns)].sort_values(list(spec.key)).reset_index(drop=True)
        atomic_write_csv(rows, run.staged)
        problems = run.audit()
    except Exception as exc:  # noqa: BLE001 - reported, never raised past the published file
        run.problems.append(f"snapshot: {exc}")
        return _result(run, "snapshot", None, None, rows_before, before, False)
    run.problems.extend(p for p in problems if is_error(p))
    run.audit_warnings = [p for p in problems if not is_error(p)]
    if any(is_error(p) for p in problems):
        return _result(run, "snapshot", None, None, rows_before, before, False)
    staged = _read_table(spec, run.staged)
    key = list(spec.key)
    if before is not None and not before.empty:
        old, new = before.set_index(key), staged.set_index(key)
        both = old.index.intersection(new.index)
        run.added = len(new.index.difference(old.index))
        differs = old.loc[both].astype(str) != new.loc[both].astype(str)
        run.changed = int(differs.any(axis=1).sum())
    else:
        run.added = len(staged)
    if promote:
        run.promote()
    return _result(run, "snapshot", None, None, rows_before, staged, ok)


def ingest_one(
    name: str,
    start: date | None = None,
    end: date | None = None,
    *,
    mode: str = "missing",
    lookback_days: int | None = None,
    ctx: BuildContext | None = None,
    promote: bool = True,
    now: datetime | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> IngestResult:
    """Fetch one platform source into its committed file(s), chunk by chunk, write-audit-publish.

    `mode="missing"` requests only the chunks of [start, end) with a missing complete day (known
    gaps excepted), so a second identical run makes zero requests. `mode="refetch"` requests every
    chunk and upserts, so corrections are picked up and `fetched_at_utc` moves; without `start`
    it begins at `refetch_start`. `end` defaults to the current UTC date plus the source's
    `end_offset_days`. With `promote=False` nothing is written: the result says what a real run
    would have done and `ok` means the audit was clean. `ok` is true iff every requested chunk was
    fetched (or skipped as complete), audited and published, including the no-op case.
    """
    spec = registry.get(name)
    if spec.mode == "external":
        raise ValueError(
            f"{name} is written by the forecast loop under data/; the platform audits it with "
            "check_one and never fetches it"
        )
    if mode not in ("missing", "refetch"):
        raise ValueError(f"mode must be 'missing' or 'refetch', got {mode!r}")
    ctx = ctx or default_context()
    now = _utc_now(now)
    run = _Run(spec, ctx, now, f"{now:%Y%m%dT%H%M%SZ}-{uuid.uuid4().hex[:8]}")
    try:
        run.stage()
        if spec.mode == "snapshot":
            return _snapshot_ingest(run, promote)
        end = end or now.date() + timedelta(days=spec.end_offset_days)
        if start is None:
            if mode == "refetch":
                start = refetch_start(name, end, lookback_days=lookback_days, ctx=ctx, now=now)
            else:
                start = spec.default_start
        return _window_ingest(run, start, end, mode, promote, sleep)
    finally:
        run.cleanup()


# -- the audit --------------------------------------------------------------------------------


def _header(path: Path) -> list[str]:
    with open(path, encoding="utf-8") as fh:
        return fh.readline().rstrip("\r\n").split(",")


def _check_sites(spec: SourceSpec, df: pd.DataFrame, ts: pd.Series) -> list[str]:
    """Each site has a gap-free hourly grid between its first and last stamp, and every site
    ends on the same stamp."""
    problems = []
    last_stamps = set()
    for name, part in df.groupby(list(spec.group_columns), sort=True):
        stamps = pd.DatetimeIndex(ts.loc[part.index]).sort_values()
        missing = pd.date_range(stamps.min(), stamps.max(), freq="h").difference(stamps)
        if len(missing):
            label = name[0] if isinstance(name, tuple) else name
            n = len(missing)
            problems.append(f"site {label}: {n} missing hourly stamp(s), first {missing[0]}")
        last_stamps.add(stamps.max())
    if len(last_stamps) > 1:
        problems.append(f"sites do not share the last stamp: {sorted(map(str, last_stamps))}")
    return problems


def _check_fmm_days(
    ts: pd.Series, node_dir: Path, node: str, window: tuple[date, date] | None = None
) -> list[str]:
    """96 intervals on every complete UTC day of the trailing 45 days. The newest UTC day of the
    file is partial by construction (a window ends at the current day, whose intervals are
    published through the day) and is not judged. A day listed in known_gaps.csv is a warning.
    With `window`, the chunk an ingest has just landed, only its days can fail: a hole elsewhere
    in the file is not the chunk's doing and is reported as one warning, so an older tranche
    lands whether or not it touches the existing data, and a hole wider than one chunk is filled
    chunk by chunk; `ingest check`, without a window, reports every short day as an error."""
    problems = []
    outside = []
    days = _utc_dates(ts)
    last = days.max()
    counts = days.value_counts()
    known = _known_gap_dates(node_dir, node)
    day = max(days.min(), last - timedelta(days=TRAILING_GRID_DAYS))
    while day < last:
        n = int(counts.get(day, 0))
        if n != ROWS_PER_DAY["15min"]:
            if day in known:
                problems.append(f"warn: short day {day} n={n} (known gap)")
            elif window is not None and not (window[0] <= day < window[1]):
                outside.append(day)
            else:
                problems.append(f"day {day} has {n} intervals, expected 96")
        day += timedelta(days=1)
    if outside:
        problems.append(
            f"warn: {len(outside)} short day(s) outside the chunk in the file's trailing "
            f"{TRAILING_GRID_DAYS} days, first {outside[0]}"
        )
    return problems


def _check_hourly_tail(ts: pd.Series) -> list[str]:
    last = ts.max()
    first = max(ts.min(), last - pd.Timedelta(days=TRAILING_GRID_DAYS))
    missing = pd.date_range(first, last, freq="h").difference(pd.DatetimeIndex(ts))
    if len(missing):
        days = TRAILING_GRID_DAYS
        return [
            f"{len(missing)} missing hourly stamp(s) in the trailing {days} days, "
            f"first {missing[0]}"
        ]
    return []


def _check_report_days(ts: pd.Series) -> list[str]:
    days = set(_utc_dates(ts))
    last = max(days)
    window = {last - timedelta(days=i) for i in range(OUTAGE_WINDOW_DAYS)}
    missing = sorted(window - days)
    if len(missing) > OUTAGE_MAX_MISSING:
        return [
            f"{len(missing)} report days missing in the trailing {OUTAGE_WINDOW_DAYS} "
            f"(at most {OUTAGE_MAX_MISSING} allowed), first {missing[0]}"
        ]
    if missing:
        listed = ", ".join(map(str, missing))
        return [
            f"warn: {len(missing)} report day(s) missing in the trailing "
            f"{OUTAGE_WINDOW_DAYS}: {listed}"
        ]
    return []


def _check_pacific_days(ts: pd.Series) -> list[str]:
    """Business-day data stamped at Pacific midnight: one row per Pacific date, no continuity
    check (weekends and holidays have no row, and a UTC-date rule would split a day at DST)."""
    pacific = ts.dt.tz_convert(MARKET_TZ).dt.date
    dupes = pacific[pacific.duplicated()]
    if len(dupes):
        return [f"{len(dupes)} Pacific date(s) with more than one row, first {dupes.iloc[0]}"]
    return []


def check_one(
    name: str,
    *,
    path: Path | None = None,
    ctx: BuildContext | None = None,
    now: datetime | None = None,
    window: tuple[date, date] | None = None,
) -> list[str]:
    """Audit one source; returns problems, of which those prefixed `warn: ` do not block.

    `path` overrides the registry location (the staged copy during ingest, or a copy of the
    dataset); for fmm_lmp it is the node directory and known_gaps.csv is read from its parent.
    The row count is compared with the published file, so a staged result that lost rows is
    refused. `window` is the half-open UTC date range an ingest is auditing: only FMM days
    inside it fail the day-completeness rule, short days elsewhere are a warning (the whole
    trailing window is judged without it). Read-only for every source.
    """
    spec = registry.get(name)
    ctx = ctx or default_context()
    now = _utc_now(now)
    published = source_path(spec, ctx)
    target = Path(path) if path is not None else published
    yearly = spec.partition == "year"

    files = fmm.year_files(target) if yearly else ([target] if target.is_file() else [])
    if not files:
        what = f"{target} (no year file)" if yearly else str(target)
        if spec.mode != "external" and not spec.required and path is None:
            return [f"warn: file not found: {what} (nothing fetched yet)"]
        return [f"file not found: {what}"]
    if any(f.stat().st_size == 0 for f in files):
        return [f"file is empty: {target}"]

    problems: list[str] = []
    for f in files:
        header = _header(f)
        if spec.columns is not None and header != list(spec.columns):
            problems.append(f"{f.name}: header {header} != {list(spec.columns)}")
        elif spec.columns is None and header[:1] != [spec.time_column]:
            problems.append(f"{f.name}: first column {header[:1]} != [{spec.time_column}]")
    if problems:
        return problems

    columns = None if spec.columns is not None else [spec.time_column]
    df = _read_table(spec, target, columns=columns)
    if df is None or df.empty:
        return ["no rows"]

    key = list(spec.key)
    index = pd.MultiIndex.from_frame(df[key]) if len(key) > 1 else pd.Index(df[key[0]])
    if not index.is_unique:
        problems.append(f"{len(index) - index.nunique()} duplicate key(s) on {key}")
    if not index.is_monotonic_increasing:
        problems.append(f"rows are not sorted by {key}")

    if spec.time_column:
        raw = df[spec.time_column].astype(str)
        ts = _parse_ts(raw)
        bad = ~raw.str.match(TS_PATTERN) | ts.isna()
        if bad.any():
            first = raw[bad].iloc[0]
            n = int(bad.sum())
            problems.append(
                f"{spec.time_column}: {n} value(s) are not tz-aware UTC, first {first!r}"
            )
            return problems
        if index.is_unique and spec.group_columns:
            problems.extend(_check_sites(spec, df, ts))
        elif index.is_unique and spec.step == "15min":
            problems.extend(_check_fmm_days(ts, target, ctx.node, window))
        elif index.is_unique and spec.step == "1h":
            problems.extend(_check_hourly_tail(ts))
        elif index.is_unique and spec.step == "1D":
            problems.extend(_check_report_days(ts))
        elif index.is_unique and spec.step == "pt_day":
            problems.extend(_check_pacific_days(ts))
        bar = spec.freshness_warn_hours
        if bar is not None:
            lag = (now - ts.max().to_pydatetime()).total_seconds() / 3600
            if lag > bar:
                stamp = ts.max().strftime(fmm.TS_FORMAT)
                problems.append(f"warn: stale: last stamp {stamp} is {lag:.0f} h old (bar {bar} h)")

    if yearly:
        residual = (df["lmp"] - df[["mce", "mcc", "mcl", "mghg"]].sum(axis=1)).abs()
        residual = residual.round(fmm.RESIDUAL_DECIMALS)
        broken = int((residual > fmm.IDENTITY_TOLERANCE).sum() + residual.isna().sum())
        if broken:
            tol = fmm.IDENTITY_TOLERANCE
            problems.append(f"{broken} row(s) break lmp = mce + mcc + mcl + mghg beyond {tol}")

    if path is not None and target != published:
        previous = _read_table(spec, published, columns=columns)
        if previous is not None and len(df) < len(previous):
            problems.append(
                f"row count shrank from {len(previous)} to {len(df)} against the published file"
            )
    return problems
