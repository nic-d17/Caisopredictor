"""Window ingest of the FMM source against a fake OASIS on a temporary lake: year routing,
idempotency, partial progress, repair, refetch, chunk halving, known gaps, quarantine."""

from datetime import date, timedelta

import pandas as pd
import pytest
from ingest_fakes import FakeOasis, at, no_sleep

from caiso_platform import estimator_api as est
from caiso_platform.ingest import core, fmm

NODE = "TH_SP15_GEN-APND"


@pytest.fixture
def oasis(monkeypatch):
    fake = FakeOasis(at(date(2026, 1, 20)))
    monkeypatch.setattr(est, "oasis_chunk", fake)
    return fake


def node_dir(ctx):
    return ctx.lake_raw_dir / "fmm_lmp" / NODE


def run(ctx, oasis, start=None, end=None, **kw):
    kw.setdefault("now", oasis.now)
    return core.ingest_one("fmm_lmp", start, end, ctx=ctx, sleep=no_sleep, **kw)


def test_first_run_writes_year_files_split_at_the_boundary(tmp_lake_ctx, oasis):
    result = run(tmp_lake_ctx, oasis, date(2025, 12, 20))
    assert result.ok and result.problems == []
    assert result.requests == 2  # 2025-12-20..2026-01-14 and 2026-01-14..2026-01-21
    assert oasis.calls[0] == (date(2026, 1, 14), date(2026, 1, 21))  # newest first
    files = sorted(p.name for p in node_dir(tmp_lake_ctx).iterdir())
    assert files == ["2025.csv", "2026.csv"]
    y2025 = pd.read_csv(node_dir(tmp_lake_ctx) / "2025.csv")
    y2026 = pd.read_csv(node_dir(tmp_lake_ctx) / "2026.csv")
    assert list(y2025.columns) == list(fmm.RAW.columns)
    assert len(y2025) == 12 * 96 and y2025["ts_utc"].iloc[-1] == "2025-12-31 23:45:00+00:00"
    assert y2026["ts_utc"].iloc[0] == "2026-01-01 00:00:00+00:00"
    assert len(y2026) == 19 * 96 + 21 * 4 + 2  # today partial through 21:30 UTC
    assert set(y2026["fetched_at_utc"]) == {"2026-01-20 21:30:00+00:00"}
    assert result.rows_after == len(y2025) + len(y2026) == result.rows_added
    assert result.max_ts_utc == "2026-01-20 21:15:00+00:00"
    assert result.lag_hours == pytest.approx(0.25)
    assert core.check_one("fmm_lmp", ctx=tmp_lake_ctx, now=oasis.now) == []


def test_identical_second_run_makes_no_request_and_leaves_the_bytes(tmp_lake_ctx, oasis):
    run(tmp_lake_ctx, oasis, date(2025, 12, 20))
    before = {p.name: p.read_bytes() for p in node_dir(tmp_lake_ctx).iterdir()}
    oasis.calls.clear()
    again = run(tmp_lake_ctx, oasis, date(2025, 12, 20))
    assert again.ok and again.requests == 0 and oasis.calls == []
    assert (again.rows_added, again.rows_changed, again.rows_before, again.rows_after) == (
        0,
        0,
        again.rows_after,
        again.rows_after,
    )
    assert {p.name: p.read_bytes() for p in node_dir(tmp_lake_ctx).iterdir()} == before


def test_no_op_run_on_an_empty_range_is_ok(tmp_lake_ctx, oasis):
    result = run(tmp_lake_ctx, oasis, date(2026, 1, 21), date(2026, 1, 21))
    assert result.ok and result.requests == 0 and result.rows_after == 0


def test_failure_in_chunk_three_keeps_the_first_two_and_a_rerun_fetches_the_rest(
    tmp_lake_ctx, oasis
):
    # Newest first: chunk 3 is 2025-12-02..2025-12-27; a persistent failure there halves the
    # chunk down to single days, which land one by one until the failing day stops the run.
    oasis.fail_days = {date(2025, 12, 10)}
    result = run(tmp_lake_ctx, oasis, date(2025, 11, 20))
    assert not result.ok
    assert any("2025-12-10" in p and "boom" in p for p in result.problems)
    y2025 = pd.read_csv(node_dir(tmp_lake_ctx) / "2025.csv", dtype=str)
    days = sorted(set(y2025["ts_utc"].str[:10]))
    assert (
        days[0] == "2025-12-11" and days[-1] == "2025-12-31"
    )  # chunks 1 and 2 plus the part after
    assert result.rows_added == len(y2025) + len(pd.read_csv(node_dir(tmp_lake_ctx) / "2026.csv"))
    oasis.fail_days = set()
    oasis.calls.clear()
    rerun = run(tmp_lake_ctx, oasis, date(2025, 11, 20))
    assert rerun.ok
    assert oasis.calls == [(date(2025, 11, 20), date(2025, 12, 15))]  # chunks 1 and 2 untouched
    assert core.check_one("fmm_lmp", ctx=tmp_lake_ctx, now=oasis.now) == []


def test_a_deleted_interior_day_is_repaired(tmp_lake_ctx, oasis):
    run(tmp_lake_ctx, oasis, date(2025, 12, 20))
    path = node_dir(tmp_lake_ctx) / "2026.csv"
    table = pd.read_csv(path, dtype=str)
    table[~table["ts_utc"].str.startswith("2026-01-05")].to_csv(path, index=False)
    oasis.calls.clear()
    result = run(tmp_lake_ctx, oasis, date(2025, 12, 20))
    assert result.ok and result.requests == 1 and result.rows_added == 96
    assert oasis.calls == [(date(2025, 12, 20), date(2026, 1, 14))]
    repaired = pd.read_csv(path, dtype=str)
    assert (repaired["ts_utc"].str.startswith("2026-01-05")).sum() == 96
    assert repaired["ts_utc"].is_monotonic_increasing


def test_refetch_with_one_changed_price_reports_the_change_and_moves_the_stamp(tmp_lake_ctx, oasis):
    run(tmp_lake_ctx, oasis, date(2026, 1, 1))
    oasis.price_shift = {"2026-01-10T12:00:00-00:00": 3.0}
    later = at(date(2026, 1, 21))
    oasis.now = later
    result = run(tmp_lake_ctx, oasis, date(2026, 1, 1), mode="refetch", now=later)
    # Added: the rest of the 20th (10 intervals) and the 21st so far (86); one price changed.
    assert result.ok and result.rows_changed == 1 and result.rows_added == 10 + 86
    table = pd.read_csv(node_dir(tmp_lake_ctx) / "2026.csv", dtype={"ts_utc": str})
    hit = table[table["ts_utc"] == "2026-01-10 12:00:00+00:00"].iloc[0]
    assert hit["mce"] == pytest.approx(30.0 + 12 + 10 / 1000 + 3.0, abs=1e-5)
    assert set(table["fetched_at_utc"]) == {"2026-01-21 21:30:00+00:00"}


def test_short_chunk_triggers_halving_and_the_size_is_restored_once_the_day_is_judged(
    tmp_lake_ctx, oasis
):
    oasis.short_days = {date(2026, 1, 3): 90}
    result = run(tmp_lake_ctx, oasis, date(2025, 12, 1))
    assert result.ok
    sizes = [(b - a).days for a, b in oasis.calls]
    # The chunk holding the short day is halved 25, 12, 6, 3, 1 and the short day itself is
    # asked for twice; a short day is a gap, not a range limit, so the size then goes back to
    # 25: the untouched older range is one request, not 25 one-day ones.
    assert [s for s in dict.fromkeys(sizes) if s != 1] == [25, 12, 6, 3]
    short = oasis.calls.index((date(2026, 1, 3), date(2026, 1, 4)))
    assert oasis.calls[short + 1] == (date(2026, 1, 3), date(2026, 1, 4))
    assert oasis.calls[-1] == (date(2025, 12, 1), date(2025, 12, 26))
    assert sizes[short + 2 :] == [1, 1, 6, 25]  # the sub-chunks already split, then the rest
    assert result.requests == 13
    assert "warn: short day 2026-01-03 n=90" in result.problems
    assert core.check_one("fmm_lmp", ctx=tmp_lake_ctx, now=oasis.now) == [
        "warn: short day 2026-01-03 n=90 (known gap)"
    ]


def test_a_range_limit_keeps_the_smaller_size_for_the_rest_of_the_run(tmp_lake_ctx, oasis):
    # OASIS refuses a request longer than its limit with an error: a chunk that raises is
    # halved, and the size that then works stays for every following chunk.
    oasis.max_days = 12
    result = run(tmp_lake_ctx, oasis, date(2025, 12, 1))
    assert result.ok and result.problems == []
    sizes = [(b - a).days for a, b in oasis.calls]
    assert sizes[0] == 25 and max(sizes[1:]) == 12  # the first request raised, 12 then works
    assert oasis.calls[-2:] == [
        (date(2025, 12, 13), date(2025, 12, 25)),
        (date(2025, 12, 1), date(2025, 12, 13)),
    ]
    assert result.requests == 7


def test_a_day_short_twice_lands_in_known_gaps_and_is_skipped_next_time(tmp_lake_ctx, oasis):
    oasis.short_days = {date(2026, 1, 3): 90}
    run(tmp_lake_ctx, oasis, date(2026, 1, 1))
    gaps = pd.read_csv(tmp_lake_ctx.lake_raw_dir / "fmm_lmp" / "known_gaps.csv", dtype=str)
    assert gaps.to_dict("records") == [
        {
            "node": NODE,
            "utc_date": "2026-01-03",
            "n_intervals": "90",
            "recorded_at_utc": "2026-01-20 21:30:00+00:00",
        }
    ]
    assert core.check_one("fmm_lmp", ctx=tmp_lake_ctx, now=oasis.now) == [
        "warn: short day 2026-01-03 n=90 (known gap)"
    ]
    oasis.calls.clear()
    again = run(tmp_lake_ctx, oasis, date(2026, 1, 1))
    assert again.ok and again.requests == 0
    oasis.calls.clear()
    refetch = run(tmp_lake_ctx, oasis, date(2026, 1, 1), mode="refetch")
    assert refetch.requests > 0 and "warn: short day 2026-01-03 n=90" in refetch.problems


def test_a_chunk_with_more_than_one_percent_quarantined_is_refused(tmp_lake_ctx, oasis):
    oasis.drop = {
        (f"2026-01-{d:02d}T{h:02d}:00:00-00:00", "MCL")
        for d in range(2, 20)
        for h in range(0, 24, 8)
    }  # 54 of 1,826 intervals lack a component: well above 1%
    result = run(tmp_lake_ctx, oasis, date(2026, 1, 1))
    assert not result.ok and result.requests == 1
    assert result.rows_quarantined == 54
    assert any("quarantined (more than 1%)" in p for p in result.problems)
    assert not (node_dir(tmp_lake_ctx) / "2026.csv").exists() or (
        pd.read_csv(node_dir(tmp_lake_ctx) / "2026.csv").empty
    )
    quarantine = list((tmp_lake_ctx.derived_dir / "_quarantine").glob("fmm_lmp_*.csv"))
    assert len(quarantine) == 1 and len(pd.read_csv(quarantine[0])) == 54


def test_a_few_quarantined_intervals_are_landed_and_warned_about(tmp_lake_ctx, oasis):
    oasis.break_identity = {"2026-01-05T06:00:00-00:00"}
    result = run(tmp_lake_ctx, oasis, date(2026, 1, 1))
    assert result.ok and result.rows_quarantined == 1
    assert any(p.startswith("warn: quarantined n=1") for p in result.problems)
    table = pd.read_csv(node_dir(tmp_lake_ctx) / "2026.csv", dtype=str)
    assert "2026-01-05 06:00:00+00:00" not in set(table["ts_utc"])
    # The refused interval leaves the day short: it is a known gap until a refetch fills it.
    assert "warn: short day 2026-01-05 n=95" in result.problems
    assert core.check_one("fmm_lmp", ctx=tmp_lake_ctx, now=oasis.now) == [
        "warn: short day 2026-01-05 n=95 (known gap)"
    ]
    oasis.break_identity = set()
    refetch = run(tmp_lake_ctx, oasis, date(2026, 1, 1), mode="refetch")
    assert refetch.ok and refetch.rows_added == 1 and refetch.rows_quarantined == 0
    gaps = pd.read_csv(tmp_lake_ctx.lake_raw_dir / "fmm_lmp" / "known_gaps.csv", dtype=str)
    assert gaps.empty
    assert core.check_one("fmm_lmp", ctx=tmp_lake_ctx, now=oasis.now) == []


def test_dry_run_writes_nothing_and_reports_what_it_would_add(tmp_lake_ctx, oasis):
    result = run(tmp_lake_ctx, oasis, date(2026, 1, 1), promote=False)
    assert result.ok and result.requests == 1 and result.rows_added > 0
    assert not node_dir(tmp_lake_ctx).exists()
    assert not list((tmp_lake_ctx.derived_dir / "_stage").iterdir())


def test_stage_is_cleaned_after_a_run(tmp_lake_ctx, oasis):
    run(tmp_lake_ctx, oasis, date(2026, 1, 1))
    assert not list((tmp_lake_ctx.derived_dir / "_stage").iterdir())


ERROR_DOCUMENT = (
    "OASIS request failed after retries: OASIS returned an error document: "
    '<?xml version="1.0" encoding="UTF-8"?> ... <m:DISCLAIMER>The contents of these pages'
)  # the request function exposes only the document's head, before ERR_CODE


def days_held(ctx, year: str) -> list[str]:
    table = pd.read_csv(node_dir(ctx) / f"{year}.csv", dtype=str)
    return sorted(set(table["ts_utc"].str[:10]))


def test_retention_edge_at_the_requested_start_records_the_day_and_stops(tmp_lake_ctx, oasis):
    # Every day up to 2025-12-10 is before the edge: the one-day chunk that fails after the
    # halving is the requested start, with nothing older held, so it is read as the edge.
    oasis.fail_days = {d for d in (date(2025, 12, 1) + timedelta(days=i) for i in range(10))}
    oasis.fail_message = ERROR_DOCUMENT
    result = run(tmp_lake_ctx, oasis, date(2025, 12, 10), date(2025, 12, 20))
    assert result.ok
    assert [p for p in result.problems if not p.startswith("warn: stale")] == [
        "warn: no data for 2025-12-10: OASIS error document at the requested start "
        "(retention edge or outage); recorded as a known gap"
    ]
    gaps = pd.read_csv(tmp_lake_ctx.lake_raw_dir / "fmm_lmp" / "known_gaps.csv", dtype=str)
    assert gaps["utc_date"].tolist() == ["2025-12-10"] and gaps["n_intervals"].tolist() == ["0"]
    assert days_held(tmp_lake_ctx, "2025")[0] == "2025-12-11"
    oasis.calls.clear()
    again = run(tmp_lake_ctx, oasis, date(2025, 12, 10), date(2025, 12, 20))
    assert again.ok and again.requests == 0  # the edge day is a known gap, the rest complete


def test_error_document_inside_the_requested_range_fails_the_run_and_records_nothing(
    tmp_lake_ctx, oasis
):
    # The same edge, but the request starts earlier: the failing day 2025-12-10 is not the
    # requested start, so by position it may as well be an outage. The run fails naming the
    # chunk, keeps the newer days it landed, and records no gap.
    oasis.fail_days = {d for d in (date(2025, 12, 1) + timedelta(days=i) for i in range(10))}
    oasis.fail_message = ERROR_DOCUMENT
    result = run(tmp_lake_ctx, oasis, date(2025, 12, 1), date(2025, 12, 20))
    assert not result.ok
    [problem] = [p for p in result.problems if core.is_error(p)]
    assert problem.startswith("chunk 2025-12-10..2025-12-11: OASIS request failed")
    assert problem.endswith(
        "(retention edge or outage; a backfill ends at the edge at its start only)"
    )
    assert oasis.calls.count((date(2025, 12, 10), date(2025, 12, 11))) == 2  # retried once
    assert not (tmp_lake_ctx.lake_raw_dir / "fmm_lmp" / "known_gaps.csv").exists()
    assert days_held(tmp_lake_ctx, "2025") == [f"2025-12-{d}" for d in range(11, 20)]


def test_error_documents_on_a_forward_refetch_fail_the_run_and_leave_known_gaps_untouched(
    tmp_lake_ctx, oasis
):
    # The daily refresh on a complete file meets an OASIS outage: every answer is an error
    # document (1003 timed out, 1010 system error, ... read the same as 1000 through the
    # request function). A forward chunk is never the retention edge: the run fails, writes
    # nothing and fabricates no gap.
    run(tmp_lake_ctx, oasis, date(2026, 1, 1))
    before = {p.name: p.read_bytes() for p in node_dir(tmp_lake_ctx).iterdir()}
    oasis.now = at(date(2026, 1, 21))
    oasis.fail_days = {date(2026, 1, 1) + timedelta(days=i) for i in range(40)}
    oasis.fail_message = ERROR_DOCUMENT
    oasis.calls.clear()
    result = run(tmp_lake_ctx, oasis, mode="refetch", now=oasis.now)
    assert not result.ok and result.rows_added == 0
    assert result.requests == 6  # 16 days halved 8, 4, 2, 1, and the one-day chunk retried
    assert oasis.calls[-1] == (date(2026, 1, 6), date(2026, 1, 7))
    assert [p for p in result.problems if core.is_error(p)] == [
        f"chunk 2026-01-06..2026-01-07: {ERROR_DOCUMENT}"
    ]
    assert not (tmp_lake_ctx.lake_raw_dir / "fmm_lmp" / "known_gaps.csv").exists()
    assert {p.name: p.read_bytes() for p in node_dir(tmp_lake_ctx).iterdir()} == before


def test_an_outage_during_a_backfill_of_an_older_range_fails_and_records_nothing(
    tmp_lake_ctx, oasis
):
    # A backward walk over a range older than the file during an outage: the first one-day
    # chunk to fail is the newest day of the range, not its start, so no edge is recorded and
    # `missing` mode asks for the whole range again once OASIS is back.
    run(tmp_lake_ctx, oasis, date(2026, 1, 1))
    oasis.fail_days = {date(2025, 12, 1) + timedelta(days=i) for i in range(40)}
    oasis.fail_message = ERROR_DOCUMENT
    oasis.calls.clear()
    result = run(tmp_lake_ctx, oasis, date(2025, 12, 1), date(2025, 12, 20))
    assert not result.ok and result.rows_added == 0
    assert oasis.calls[-1] == (date(2025, 12, 19), date(2025, 12, 20))
    assert not (tmp_lake_ctx.lake_raw_dir / "fmm_lmp" / "known_gaps.csv").exists()
    assert not (node_dir(tmp_lake_ctx) / "2025.csv").exists()
    oasis.fail_days = set()
    recovered = run(tmp_lake_ctx, oasis, date(2025, 12, 1), date(2025, 12, 20))
    assert recovered.ok and recovered.requests == 1 and recovered.rows_added == 19 * 96


def test_an_older_tranche_lands_without_touching_the_existing_data(tmp_lake_ctx, oasis):
    # The file holds 2026-01-01..; a tranche ending on 2025-12-20 leaves 12 days between the
    # two. The audit judges the chunk's own days, so the tranche lands; the hole is a warning on
    # the run, an error for `ingest check`, and a `missing` run over the whole range fills it.
    run(tmp_lake_ctx, oasis, date(2026, 1, 1))
    oasis.calls.clear()
    result = run(tmp_lake_ctx, oasis, date(2025, 12, 1), date(2025, 12, 20))
    assert result.ok and result.requests == 1 and result.rows_added == 19 * 96
    assert days_held(tmp_lake_ctx, "2025") == [f"2025-12-{d:02d}" for d in range(1, 20)]
    assert [p for p in result.problems if not p.startswith("warn: stale")] == [
        "warn: 12 short day(s) outside the chunk in the file's trailing 45 days, first 2025-12-20"
    ]
    hole = core.check_one("fmm_lmp", ctx=tmp_lake_ctx, now=oasis.now)
    assert len(hole) == 12 and hole[0] == "day 2025-12-20 has 0 intervals, expected 96"
    oasis.calls.clear()
    filled = run(tmp_lake_ctx, oasis, date(2025, 12, 1))
    assert filled.ok and filled.rows_added == 12 * 96
    assert oasis.calls == [
        (date(2025, 12, 26), date(2026, 1, 20)),
        (date(2025, 12, 1), date(2025, 12, 26)),
    ]
    assert core.check_one("fmm_lmp", ctx=tmp_lake_ctx, now=oasis.now) == []


def test_a_hole_wider_than_a_chunk_is_filled_by_the_chunks_of_one_missing_run(tmp_lake_ctx, oasis):
    # Seven days deleted across the chunk boundary at 2026-01-14: the forward chunk lands first
    # although the older half of the hole is still open, then the backward chunk closes it.
    run(tmp_lake_ctx, oasis, date(2025, 12, 20))
    path = node_dir(tmp_lake_ctx) / "2026.csv"
    table = pd.read_csv(path, dtype=str)
    hole = table["ts_utc"].str[:10].between("2026-01-10", "2026-01-16")
    assert hole.sum() == 7 * 96
    table[~hole].to_csv(path, index=False)
    oasis.calls.clear()
    result = run(tmp_lake_ctx, oasis, date(2025, 12, 20))
    assert result.ok and result.requests == 2 and result.rows_added == 7 * 96
    assert oasis.calls == [
        (date(2026, 1, 14), date(2026, 1, 21)),
        (date(2025, 12, 20), date(2026, 1, 14)),
    ]
    assert result.problems == []
    assert core.check_one("fmm_lmp", ctx=tmp_lake_ctx, now=oasis.now) == []
    oasis.calls.clear()
    assert run(tmp_lake_ctx, oasis, date(2025, 12, 20)).requests == 0
