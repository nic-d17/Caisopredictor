"""Every rule of `check_one` on a crafted file: each one fails on the defect it exists for and
passes on a good file. GHG is judged per Pacific date (no false gaps at DST), outages by missing
report days, the long weather files per site."""

import dataclasses
from datetime import UTC, date, datetime, timedelta

import pandas as pd
import pytest

from caiso_platform import schemas
from caiso_platform.ingest import core
from caiso_platform.ingest.fmm import TS_FORMAT
from caiso_platform.io import atomic_write_csv

NODE = "TH_SP15_GEN-APND"
NOW = datetime(2026, 1, 20, 21, 30, tzinfo=UTC)


def stamps(start: str, periods: int, freq: str) -> pd.Series:
    idx = pd.date_range(pd.Timestamp(start, tz="UTC"), periods=periods, freq=freq)
    return pd.Series(idx.strftime(TS_FORMAT))


def fmm_frame(start: str, days: int) -> pd.DataFrame:
    ts = stamps(start, days * 96, "15min")
    mce = pd.Series(range(len(ts)), dtype=float) / 10
    return pd.DataFrame(
        {
            "ts_utc": ts,
            "lmp": mce + 2.75,
            "mce": mce,
            "mcc": 1.5,
            "mcl": -1.0,
            "mghg": 2.25,
            "fetched_at_utc": NOW.strftime(TS_FORMAT),
        }
    )


@pytest.fixture
def fmm_dir(tmp_lake_ctx):
    directory = tmp_lake_ctx.lake_raw_dir / "fmm_lmp" / NODE
    atomic_write_csv(fmm_frame("2026-01-01", 20), directory / "2026.csv")
    return directory


def check(ctx, name="fmm_lmp", **kw):
    kw.setdefault("now", NOW)
    return core.check_one(name, ctx=ctx, **kw)


def test_good_fmm_file_passes(tmp_lake_ctx, fmm_dir):
    assert check(tmp_lake_ctx) == []


def test_missing_file_is_an_error_for_a_required_source_and_a_warning_otherwise(tmp_lake_ctx):
    assert check(tmp_lake_ctx) == [
        f"file not found: {tmp_lake_ctx.lake_raw_dir / 'fmm_lmp' / NODE} (no year file)"
    ]
    [problem] = check(tmp_lake_ctx, "resource_wx_solar")
    assert problem.startswith("warn: file not found") and problem.endswith("(nothing fetched yet)")
    no_data = dataclasses.replace(tmp_lake_ctx, data_dir=tmp_lake_ctx.lake_raw_dir / "nodata")
    assert check(no_data, "lmp_dam") == [f"file not found: {no_data.data_dir / f'lmp_{NODE}.csv'}"]


def test_empty_and_header_only_files_fail(tmp_lake_ctx, fmm_dir):
    (fmm_dir / "2026.csv").write_bytes(b"")
    assert check(tmp_lake_ctx) == [f"file is empty: {fmm_dir}"]
    (fmm_dir / "2026.csv").write_text(",".join(schemas.RAW["fmm_lmp"].columns) + "\n")
    assert check(tmp_lake_ctx) == ["no rows"]


def test_header_must_equal_the_registry_columns(tmp_lake_ctx, fmm_dir):
    frame = pd.read_csv(fmm_dir / "2026.csv")
    frame.rename(columns={"mghg": "ghg"}).to_csv(fmm_dir / "2026.csv", index=False)
    [problem] = check(tmp_lake_ctx)
    assert problem.startswith("2026.csv: header [") and "'ghg'" in problem


def test_time_column_must_be_tz_aware_utc(tmp_lake_ctx, fmm_dir):
    frame = pd.read_csv(fmm_dir / "2026.csv", dtype=str)
    frame.loc[5, "ts_utc"] = "2026-01-01 01:15:00"  # naive
    frame.to_csv(fmm_dir / "2026.csv", index=False)
    assert check(tmp_lake_ctx) == [
        "ts_utc: 1 value(s) are not tz-aware UTC, first '2026-01-01 01:15:00'"
    ]


def test_key_must_be_unique_and_sorted(tmp_lake_ctx, fmm_dir):
    frame = pd.read_csv(fmm_dir / "2026.csv", dtype=str)
    pd.concat([frame, frame.iloc[[7]]]).to_csv(fmm_dir / "2026.csv", index=False)
    problems = check(tmp_lake_ctx)
    assert problems == ["1 duplicate key(s) on ['ts_utc']", "rows are not sorted by ['ts_utc']"]
    frame.iloc[::-1].to_csv(fmm_dir / "2026.csv", index=False)
    assert check(tmp_lake_ctx) == ["rows are not sorted by ['ts_utc']"]


def test_short_day_in_the_trailing_window_fails_unless_it_is_a_known_gap(tmp_lake_ctx, fmm_dir):
    frame = pd.read_csv(fmm_dir / "2026.csv", dtype=str)
    frame[frame["ts_utc"] != "2026-01-10 12:00:00+00:00"].to_csv(fmm_dir / "2026.csv", index=False)
    assert check(tmp_lake_ctx) == ["day 2026-01-10 has 95 intervals, expected 96"]
    gaps = pd.DataFrame(
        {
            "node": [NODE],
            "utc_date": ["2026-01-10"],
            "n_intervals": [95],
            "recorded_at_utc": [NOW.strftime(TS_FORMAT)],
        }
    )
    atomic_write_csv(gaps, fmm_dir.parent / "known_gaps.csv")
    assert check(tmp_lake_ctx) == ["warn: short day 2026-01-10 n=95 (known gap)"]
    # A gap recorded for another node does not excuse this one.
    atomic_write_csv(gaps.assign(node="OTHER"), fmm_dir.parent / "known_gaps.csv")
    assert check(tmp_lake_ctx) == ["day 2026-01-10 has 95 intervals, expected 96"]


def test_whole_missing_day_inside_the_trailing_window_fails(tmp_lake_ctx, fmm_dir):
    frame = pd.read_csv(fmm_dir / "2026.csv", dtype=str)
    frame[~frame["ts_utc"].str.startswith("2026-01-10")].to_csv(fmm_dir / "2026.csv", index=False)
    assert check(tmp_lake_ctx) == ["day 2026-01-10 has 0 intervals, expected 96"]


def test_the_day_rule_fails_only_inside_the_window_an_ingest_passes(tmp_lake_ctx, fmm_dir):
    frame = pd.read_csv(fmm_dir / "2026.csv", dtype=str)
    frame[~frame["ts_utc"].str.startswith("2026-01-10")].to_csv(fmm_dir / "2026.csv", index=False)
    inside = (date(2026, 1, 8), date(2026, 1, 12))
    assert check(tmp_lake_ctx, window=inside) == ["day 2026-01-10 has 0 intervals, expected 96"]
    assert check(tmp_lake_ctx, window=(date(2026, 1, 12), date(2026, 1, 20))) == [
        "warn: 1 short day(s) outside the chunk in the file's trailing 45 days, first 2026-01-10"
    ]
    assert check(tmp_lake_ctx, window=(date(2026, 1, 1), date(2026, 1, 10))) == [
        "warn: 1 short day(s) outside the chunk in the file's trailing 45 days, first 2026-01-10"
    ]  # the window is half-open
    # A known gap stays a warning whatever the window; the other rules ignore the window.
    gaps = pd.DataFrame(
        {
            "node": [NODE],
            "utc_date": ["2026-01-10"],
            "n_intervals": [0],
            "recorded_at_utc": [NOW.strftime(TS_FORMAT)],
        }
    )
    atomic_write_csv(gaps, fmm_dir.parent / "known_gaps.csv")
    assert check(tmp_lake_ctx, window=inside) == ["warn: short day 2026-01-10 n=0 (known gap)"]


def test_the_newest_day_may_be_partial_and_older_gaps_are_outside_the_window(tmp_lake_ctx, fmm_dir):
    frame = fmm_frame("2025-10-01", 70)
    frame = frame[~frame["ts_utc"].str.startswith("2025-10-05")]  # a hole 65 days before the end
    frame = frame.iloc[:-40]  # the newest day is partial
    atomic_write_csv(frame, fmm_dir / "2025.csv")
    (fmm_dir / "2026.csv").unlink()
    assert check(tmp_lake_ctx, now=datetime(2025, 12, 9, 21, 30, tzinfo=UTC)) == []


def test_component_identity_is_checked_on_every_row(tmp_lake_ctx, fmm_dir):
    frame = pd.read_csv(fmm_dir / "2026.csv")
    frame.loc[[3, 4], "lmp"] += 0.01
    frame.to_csv(fmm_dir / "2026.csv", index=False)
    assert check(tmp_lake_ctx) == ["2 row(s) break lmp = mce + mcc + mcl + mghg beyond 0.0001"]


def test_row_count_must_not_shrink_against_the_published_file(tmp_lake_ctx, fmm_dir, tmp_path):
    staged = tmp_path / "stage" / NODE
    staged.mkdir(parents=True)
    pd.read_csv(fmm_dir / "2026.csv").iloc[:-96].to_csv(staged / "2026.csv", index=False)
    assert check(tmp_lake_ctx, path=staged) == [
        "row count shrank from 1920 to 1824 against the published file"
    ]
    pd.read_csv(fmm_dir / "2026.csv").to_csv(staged / "2026.csv", index=False)
    assert check(tmp_lake_ctx, path=staged) == []


def test_freshness_is_a_warning(tmp_lake_ctx, fmm_dir):
    late = datetime(2026, 1, 23, 23, 45, tzinfo=UTC)
    assert check(tmp_lake_ctx, now=late) == [
        "warn: stale: last stamp 2026-01-20 23:45:00+00:00 is 72 h old (bar 36 h)"
    ]
    assert check(tmp_lake_ctx, now=late - timedelta(hours=37)) == []


def external_ctx(tmp_ctx, tmp_path, name: str, frame: pd.DataFrame):
    data = tmp_path / "data"
    data.mkdir(exist_ok=True)
    spec = core.registry.get(name)
    atomic_write_csv(frame, data / spec.path.format(node=tmp_ctx.node))
    return dataclasses.replace(tmp_ctx, data_dir=data)


def test_hourly_cache_grid_is_checked_on_the_trailing_45_days(tmp_ctx, tmp_path):
    frame = pd.DataFrame({"ts_utc": stamps("2025-11-01", 60 * 24, "h"), "gas": 3.5})
    ctx = external_ctx(tmp_ctx, tmp_path, "gas", frame)
    now = datetime(2025, 12, 31, 12, tzinfo=UTC)
    assert check(ctx, "gas", now=now) == []
    hole = frame[frame["ts_utc"] != "2025-12-20 05:00:00+00:00"]
    assert check(external_ctx(tmp_ctx, tmp_path, "gas", hole), "gas", now=now) == [
        "1 missing hourly stamp(s) in the trailing 45 days, first 2025-12-20 05:00:00+00:00"
    ]
    old_hole = frame[frame["ts_utc"] != "2025-11-02 05:00:00+00:00"]  # before the window
    assert check(external_ctx(tmp_ctx, tmp_path, "gas", old_hole), "gas", now=now) == []


def test_ghg_is_one_row_per_pacific_date_across_the_dst_change(tmp_ctx, tmp_path):
    # Pacific midnight is 07:00Z in PDT and 08:00Z in PST: business days around 2025-11-02.
    days = pd.date_range("2025-10-20", "2025-11-14", freq="B", tz="America/Los_Angeles")
    frame = pd.DataFrame({"ts_utc": days.tz_convert("UTC").strftime(TS_FORMAT), "ghg": 31.0})
    assert "2025-10-31 07:00:00+00:00" in set(frame["ts_utc"])
    assert "2025-11-03 08:00:00+00:00" in set(frame["ts_utc"])
    ctx = external_ctx(tmp_ctx, tmp_path, "ghg", frame)
    assert check(ctx, "ghg", now=datetime(2025, 11, 15, tzinfo=UTC)) == []
    # A second row on the same Pacific date (01:00 PST) at a different UTC instant.
    twice = pd.concat(
        [frame, pd.DataFrame({"ts_utc": ["2025-11-04 09:00:00+00:00"], "ghg": [1.0]})]
    )
    twice = twice.sort_values("ts_utc")
    assert check(
        external_ctx(tmp_ctx, tmp_path, "ghg", twice), "ghg", now=datetime(2025, 11, 15, tzinfo=UTC)
    ) == ["1 Pacific date(s) with more than one row, first 2025-11-04"]


def test_outages_tolerate_two_missing_report_days_in_the_trailing_thirty(tmp_ctx, tmp_path):
    days = pd.date_range("2026-07-01", "2026-08-26", freq="D", tz="UTC")
    frame = pd.DataFrame(
        {"ts_utc": days.strftime(TS_FORMAT), "outage_mw": 17000.0, "outage_forced_mw": 12000.0}
    )
    now = datetime(2026, 8, 27, tzinfo=UTC)
    assert check(external_ctx(tmp_ctx, tmp_path, "outages", frame), "outages", now=now) == []
    two = frame[~frame["ts_utc"].str.startswith(("2026-08-10", "2026-08-20"))]
    assert check(external_ctx(tmp_ctx, tmp_path, "outages", two), "outages", now=now) == [
        "warn: 2 report day(s) missing in the trailing 30: 2026-08-10, 2026-08-20"
    ]
    three = two[~two["ts_utc"].str.startswith("2026-08-15")]
    [problem] = check(external_ctx(tmp_ctx, tmp_path, "outages", three), "outages", now=now)
    assert problem.startswith("3 report days missing in the trailing 30 (at most 2 allowed)")
    old = frame[~frame["ts_utc"].str.startswith(("2026-07-02", "2026-07-03", "2026-07-04"))]
    assert check(external_ctx(tmp_ctx, tmp_path, "outages", old), "outages", now=now) == []


def test_wide_weather_cache_checks_only_its_time_column(tmp_ctx, tmp_path):
    frame = pd.DataFrame({"ts_utc": stamps("2026-05-01", 50 * 24, "h"), "temperature_2m__x": 20.0})
    ctx = external_ctx(tmp_ctx, tmp_path, "weather_history", frame)
    assert check(ctx, "weather_history", now=datetime(2026, 9, 1, tzinfo=UTC)) == []
    wrong = frame.rename(columns={"ts_utc": "time"})
    assert check(external_ctx(tmp_ctx, tmp_path, "weather_history", wrong), "weather_history") == [
        "weather_history.csv: first column ['time'] != [ts_utc]"
    ]


def solar_frame(hours: int) -> pd.DataFrame:
    ts = stamps("2025-01-01", hours, "h")
    parts = []
    for site in ("desert_center", "mojave"):
        parts.append(
            pd.DataFrame(
                {
                    "valid_time_utc": ts,
                    "site": site,
                    "shortwave_radiation": 100.0,
                    "direct_normal_irradiance": 200.0,
                    "diffuse_radiation": 50.0,
                    "temperature_2m": 20.0,
                    "wind_speed_10m": 3.0,
                }
            )
        )
    return pd.concat(parts).sort_values(["valid_time_utc", "site"]).reset_index(drop=True)


def test_long_weather_file_has_a_gap_free_grid_per_site_sharing_the_last_stamp(tmp_lake_ctx):
    path = tmp_lake_ctx.lake_raw_dir / "resource_weather" / "solar.csv"
    frame = solar_frame(30 * 24)
    atomic_write_csv(frame, path)
    now = datetime(2025, 2, 1, tzinfo=UTC)
    assert check(tmp_lake_ctx, "resource_wx_solar", now=now) == []
    hole = ~((frame["site"] == "mojave") & (frame["valid_time_utc"] == "2025-01-10 05:00:00+00:00"))
    atomic_write_csv(frame[hole], path)
    assert check(tmp_lake_ctx, "resource_wx_solar", now=now) == [
        "site mojave: 1 missing hourly stamp(s), first 2025-01-10 05:00:00+00:00"
    ]
    cut = ~((frame["site"] == "desert_center") & (frame["valid_time_utc"] > "2025-01-30 00"))
    atomic_write_csv(frame[cut], path)
    [problem] = check(tmp_lake_ctx, "resource_wx_solar", now=now)
    assert problem.startswith("sites do not share the last stamp")
    # Sorted by (time, site): a file sorted by site first is refused.
    atomic_write_csv(frame.sort_values(["site", "valid_time_utc"]), path)
    assert check(tmp_lake_ctx, "resource_wx_solar", now=now) == [
        "rows are not sorted by ['valid_time_utc', 'site']"
    ]


def test_snapshot_source_checks_header_key_and_order_only(tmp_lake_ctx):
    path = tmp_lake_ctx.lake_raw_dir / "resource_weather" / "sites.csv"
    columns = list(schemas.RAW["resource_wx_sites"].columns)
    frame = pd.DataFrame(
        [["mojave", "solar", "archive", "ecmwf_ifs", 35.05, -118.15, 35.0, -118.2, 850.0]],
        columns=columns,
    )
    atomic_write_csv(frame, path)
    assert check(tmp_lake_ctx, "resource_wx_sites") == []
    atomic_write_csv(pd.concat([frame, frame]), path)
    assert check(tmp_lake_ctx, "resource_wx_sites") == ["1 duplicate key(s) on ['site', 'kind']"]


def test_check_one_counts_in_utc_calendar_days_not_instants(tmp_lake_ctx, fmm_dir):
    # 20 complete days plus one interval of the 21st: the last UTC day is partial and ignored.
    frame = pd.concat([fmm_frame("2026-01-01", 20), fmm_frame("2026-01-21", 1).iloc[:1]])
    atomic_write_csv(frame, fmm_dir / "2026.csv")
    assert check(tmp_lake_ctx, now=datetime(2026, 1, 21, 0, 30, tzinfo=UTC)) == []
    assert date.fromisoformat(frame["ts_utc"].iloc[-1][:10]) == date(2026, 1, 21)
