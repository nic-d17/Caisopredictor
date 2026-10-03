"""The data-driven refetch start and the convergence of price finality under a fake clock:
whatever the cadence of refreshes, no interval older than 16 days stays provisional."""

from datetime import date, timedelta

import pandas as pd
import pytest
from ingest_fakes import FakeOasis, at, no_sleep

from caiso_platform import estimator_api as est
from caiso_platform import schemas
from caiso_platform.ingest import core, fmm

NODE = "TH_SP15_GEN-APND"


@pytest.fixture
def oasis(monkeypatch):
    fake = FakeOasis(at(date(2026, 3, 1)))
    monkeypatch.setattr(est, "oasis_chunk", fake)
    return fake


def refresh(ctx, oasis, day: date, **kw):
    """The daily refresh: a refetch at 21:30 UTC without an explicit start."""
    oasis.now = at(day)
    return core.ingest_one("fmm_lmp", mode="refetch", ctx=ctx, now=oasis.now, sleep=no_sleep, **kw)


def status(ctx, today: date) -> pd.DataFrame:
    """`rt_price_status` computed the way the warehouse does: on UTC calendar dates."""
    table = fmm.read_rows(ctx.lake_raw_dir / "fmm_lmp" / NODE)
    ts_day = pd.to_datetime(table["ts_utc"], utc=True).dt.date
    fetched_day = pd.to_datetime(table["fetched_at_utc"], utc=True).dt.date
    final_after = timedelta(days=schemas.RT_FINAL_AFTER_DAYS)
    return pd.DataFrame(
        {
            "day": ts_day,
            "age_days": [(today - d).days for d in ts_day],
            "final": [f >= d + final_after for d, f in zip(ts_day, fetched_day, strict=True)],
        }
    )


def test_refetch_start_is_the_default_start_on_an_empty_file(tmp_lake_ctx):
    assert core.refetch_start("fmm_lmp", date(2026, 3, 2), ctx=tmp_lake_ctx) == date(2023, 8, 1)


def test_refetch_start_is_the_earliest_of_the_three_rules(tmp_lake_ctx, oasis):
    core.ingest_one("fmm_lmp", date(2026, 2, 1), ctx=tmp_lake_ctx, now=oasis.now, sleep=no_sleep)
    end = date(2026, 3, 2)
    # (a) the first provisional date: fetched on 03-01, so every day after 02-15 is provisional;
    # (b) the first date after the last complete day, 03-01; (c) end - 16 = 02-14.
    assert core.refetch_start("fmm_lmp", end, ctx=tmp_lake_ctx, now=oasis.now) == date(2026, 2, 14)
    assert core.refetch_start("fmm_lmp", end, lookback_days=3, ctx=tmp_lake_ctx) == date(
        2026, 2, 16
    )
    # Weeks later rule (a) wins: the tail the first fetch left provisional is still there.
    later = date(2026, 3, 20)
    assert core.refetch_start("fmm_lmp", later + timedelta(days=1), ctx=tmp_lake_ctx) == date(
        2026, 2, 16
    )
    # Rule (b) alone: stamp every row as fetched long after its day (nothing provisional) and
    # disable the lookback; the start is the day after the last complete day, the partial 03-01.
    path = tmp_lake_ctx.lake_raw_dir / "fmm_lmp" / NODE / "2026.csv"
    table = pd.read_csv(path, dtype=str)
    table["fetched_at_utc"] = "2026-06-01 00:00:00+00:00"
    table.to_csv(path, index=False)
    assert core.refetch_start("fmm_lmp", end, lookback_days=0, ctx=tmp_lake_ctx) == date(2026, 3, 1)


def test_refetch_start_refuses_a_non_window_source(tmp_lake_ctx):
    with pytest.raises(ValueError, match="snapshot"):
        core.refetch_start("resource_wx_sites", date(2026, 3, 2), ctx=tmp_lake_ctx)


def test_thirty_daily_refreshes_leave_nothing_older_than_sixteen_days_provisional(
    tmp_lake_ctx, oasis
):
    first = date(2026, 3, 1)
    core.ingest_one("fmm_lmp", date(2026, 2, 1), ctx=tmp_lake_ctx, now=oasis.now, sleep=no_sleep)
    for k in range(1, 31):
        result = refresh(tmp_lake_ctx, oasis, first + timedelta(days=k))
        assert result.ok and 1 <= result.requests <= 2, result
        today = first + timedelta(days=k)
        frame = status(tmp_lake_ctx, today)
        assert frame.loc[frame["age_days"] >= 16, "final"].all(), f"day {k}"
    frame = status(tmp_lake_ctx, first + timedelta(days=30))
    # Younger intervals are provisional by the rule, so the status is not trivially final.
    assert not frame.loc[frame["age_days"] < 14, "final"].any()
    assert frame["day"].max() == first + timedelta(days=30)
    assert core.check_one("fmm_lmp", ctx=tmp_lake_ctx, now=oasis.now) == []


def test_two_refreshes_eighteen_days_apart_converge_too(tmp_lake_ctx, oasis):
    first = date(2026, 3, 1)
    core.ingest_one("fmm_lmp", date(2026, 2, 1), ctx=tmp_lake_ctx, now=oasis.now, sleep=no_sleep)
    for k in (18, 36):
        today = first + timedelta(days=k)
        result = refresh(tmp_lake_ctx, oasis, today)
        assert result.ok
        frame = status(tmp_lake_ctx, today)
        assert frame.loc[frame["age_days"] >= 16, "final"].all(), f"day {k}"
        assert frame["day"].max() == today  # the gap between refreshes was filled too
    assert core.check_one("fmm_lmp", ctx=tmp_lake_ctx, now=oasis.now) == []
