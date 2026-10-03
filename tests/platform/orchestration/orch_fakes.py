"""Fakes for the orchestration tests: stand-ins for the ingest core and the build that record
what the flows call and answer as told, and a synthetic FMM fetch for the runs that go through
the real core."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

import pandas as pd

from caiso_platform.ingest import core, fmm

NODE = "TH_SP15_GEN-APND"


class Fakes:
    """`ingest_one`, `check_one`, `run_facts`, `dbt_build` and `run_dbt` as the flows call
    them, recording the order of every call. `not_ok` names sources whose ingest ends
    `ok=False`; `check_problems` maps a source to the audit problems it reports; `dbt_rc` is
    the exit code `dbt_build` returns."""

    def __init__(self):
        self.order: list[str] = []
        self.ingested: list[tuple] = []
        self.checked: list[str] = []
        self.not_ok: set[str] = set()
        self.check_problems: dict[str, list[str]] = {}
        self.dbt_rc = 0
        self.dbt_docs: list[bool] = []
        self.freshness_calls = 0

    def ingest_one(
        self,
        name,
        start=None,
        end=None,
        *,
        mode="missing",
        lookback_days=None,
        ctx=None,
        promote=True,
        now=None,
        sleep=None,
    ):
        self.order.append(f"ingest:{name}")
        self.ingested.append((name, start, end, mode, lookback_days))
        ok = name not in self.not_ok
        return core.IngestResult(
            source=name,
            mode=mode,
            start=start.isoformat() if start else None,
            end=end.isoformat() if end else None,
            rows_before=0,
            rows_after=96,
            rows_added=96,
            rows_changed=0,
            rows_quarantined=0,
            max_ts_utc="2026-09-03 23:45:00+00:00",
            lag_hours=1.0,
            requests=1,
            problems=[] if ok else [f"chunk {start}..{end}: OASIS request failed: boom"],
            ok=ok,
        )

    def check_one(self, name, *, path=None, ctx=None, now=None, window=None):
        self.order.append(f"check:{name}")
        self.checked.append(name)
        return list(self.check_problems.get(name, []))

    def run_facts(self, ctx, only=None):
        self.order.append("facts")
        return []

    def dbt_build(self, ctx, *, select=None, exclude=None, extra_args=(), docs=False):
        self.order.append("dbt")
        self.dbt_docs.append(docs)
        return self.dbt_rc

    def run_dbt(self, args, ctx):
        self.order.append("dbt:" + " ".join(args))
        self.freshness_calls += 1
        return 0


def synthetic_fetch_window(start: date, end: date, *, node: str = NODE, chunk=None) -> pd.DataFrame:
    """Parsed FMM rows for every fifteen-minute interval of [start, end): the identity holds
    exactly, nothing is quarantined. Stands in for `fmm.fetch_window`."""
    idx = pd.date_range(
        pd.Timestamp(start, tz="UTC"), pd.Timestamp(end, tz="UTC"), freq="15min", inclusive="left"
    )
    mce = 30.0 + idx.hour + idx.minute / 60
    rows = pd.DataFrame(
        {
            "ts_utc": fmm.format_ts(idx).to_numpy(),
            "lmp": mce + 1.5 - 1.0 + 2.25,
            "mce": mce,
            "mcc": 1.5,
            "mcl": -1.0,
            "mghg": 2.25,
        }
    )
    return rows


class CountingFetch:
    """`synthetic_fetch_window` that counts its calls."""

    def __init__(self):
        self.calls: list[tuple[date, date]] = []

    def __call__(self, start, end, *, node=NODE, chunk=None):
        self.calls.append((start, end))
        return synthetic_fetch_window(start, end, node=node, chunk=chunk)


def complete_days_ago(n: int, length: int) -> tuple[date, date]:
    """A half-open range of `length` complete UTC days ending `n` days before the current UTC
    day, so the real core judges every day of it as complete."""
    end = datetime.now(UTC).date() - timedelta(days=n)
    return end - timedelta(days=length), end
