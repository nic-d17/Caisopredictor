"""Write-audit-publish: a staged result that fails its audit never reaches the published file;
snapshot sources are replaced whole; external sources are audited and never fetched."""

import dataclasses
import os
import shutil
from datetime import UTC, date, datetime

import pandas as pd
import pytest
from ingest_fakes import FakeOasis, at, no_sleep

from caiso_platform import estimator_api as est
from caiso_platform import schemas
from caiso_platform.ingest import core, registry, resource_weather
from caiso_platform.io import atomic_write_csv

NODE = "TH_SP15_GEN-APND"
SITES = pd.DataFrame(
    {
        "site": ["desert_center", "mojave", "san_gorgonio", "tehachapi"],
        "kind": ["solar", "solar", "wind", "wind"],
        "endpoint": ["archive", "archive", "historical-forecast", "historical-forecast"],
        "model": ["ecmwf_ifs", "ecmwf_ifs", "gfs_hrrr", "gfs_hrrr"],
        "requested_latitude": [33.71, 35.05, 33.92, 35.10],
        "requested_longitude": [-115.40, -118.15, -116.55, -118.30],
        "grid_latitude": [33.7, 35.0, 33.9, 35.1],
        "grid_longitude": [-115.4, -118.2, -116.5, -118.3],
        "grid_elevation_m": [200.0, 850.0, 300.0, 1200.0],
    }
)[list(schemas.RAW["resource_wx_sites"].columns)]


@pytest.fixture
def oasis(monkeypatch):
    fake = FakeOasis(at(date(2026, 1, 20)))
    monkeypatch.setattr(est, "oasis_chunk", fake)
    return fake


def test_a_staged_result_that_lost_rows_is_refused_and_the_published_bytes_stay(
    tmp_lake_ctx, oasis, monkeypatch
):
    core.ingest_one("fmm_lmp", date(2026, 1, 1), ctx=tmp_lake_ctx, now=oasis.now, sleep=no_sleep)
    path = tmp_lake_ctx.lake_raw_dir / "fmm_lmp" / NODE / "2026.csv"
    before = path.read_bytes()
    real_upsert = core._Run.upsert

    def truncating_upsert(self, rows, mode):
        stats = real_upsert(self, rows, mode)
        staged = self.staged / "2026.csv"
        table = pd.read_csv(staged, dtype=str)
        atomic_write_csv(table.iloc[:-50], staged)  # a writer that lost fifty rows
        return stats

    monkeypatch.setattr(core._Run, "upsert", truncating_upsert)
    result = core.ingest_one(
        "fmm_lmp", date(2026, 1, 1), mode="refetch", ctx=tmp_lake_ctx, now=oasis.now, sleep=no_sleep
    )
    assert not result.ok
    assert any("row count shrank" in p for p in result.problems)
    assert path.read_bytes() == before


def test_snapshot_source_is_replaced_whole_and_unchanged_bytes_stay_identical(
    tmp_lake_ctx, monkeypatch
):
    calls = []

    def fetch_sites(*, get=None):
        calls.append(1)
        return SITES.sample(frac=1, random_state=1)  # unsorted, as a fetcher may return it

    monkeypatch.setattr(resource_weather, "fetch_sites", fetch_sites)
    result = core.ingest_one("resource_wx_sites", ctx=tmp_lake_ctx)
    assert result.ok and result.requests == 1 and result.rows_added == 4
    path = tmp_lake_ctx.lake_raw_dir / "resource_weather" / "sites.csv"
    table = pd.read_csv(path)
    assert list(table.columns) == list(SITES.columns)
    assert list(table["site"]) == ["desert_center", "mojave", "san_gorgonio", "tehachapi"]
    stamp = path.stat().st_mtime_ns
    again = core.ingest_one("resource_wx_sites", ctx=tmp_lake_ctx)
    assert again.ok and (again.rows_added, again.rows_changed) == (0, 0)
    assert path.stat().st_mtime_ns == stamp and len(calls) == 2
    revised = SITES.copy()
    revised.loc[revised["site"] == "mojave", "grid_elevation_m"] = 900.0
    monkeypatch.setattr(resource_weather, "fetch_sites", lambda *, get=None: revised)
    changed = core.ingest_one("resource_wx_sites", ctx=tmp_lake_ctx)
    assert changed.ok and (changed.rows_added, changed.rows_changed) == (0, 1)
    assert pd.read_csv(path).set_index("site").loc["mojave", "grid_elevation_m"] == 900.0


def test_snapshot_that_lost_a_site_is_refused(tmp_lake_ctx, monkeypatch):
    monkeypatch.setattr(resource_weather, "fetch_sites", lambda *, get=None: SITES)
    core.ingest_one("resource_wx_sites", ctx=tmp_lake_ctx)
    path = tmp_lake_ctx.lake_raw_dir / "resource_weather" / "sites.csv"
    before = path.read_bytes()
    monkeypatch.setattr(resource_weather, "fetch_sites", lambda *, get=None: SITES.iloc[:3])
    result = core.ingest_one("resource_wx_sites", ctx=tmp_lake_ctx)
    assert not result.ok and any("row count shrank" in p for p in result.problems)
    assert path.read_bytes() == before


def test_snapshot_fetch_failure_is_reported_not_raised(tmp_lake_ctx, monkeypatch):
    def failing(*, get=None):
        raise RuntimeError("open-meteo down")

    monkeypatch.setattr(resource_weather, "fetch_sites", failing)
    result = core.ingest_one("resource_wx_sites", ctx=tmp_lake_ctx)
    assert not result.ok and result.problems == ["snapshot: open-meteo down"]


@pytest.mark.parametrize("name", registry.EXTERNAL_SOURCES)
def test_external_sources_are_never_fetched(name, tmp_lake_ctx):
    with pytest.raises(ValueError, match="forecast loop"):
        core.ingest_one(name, ctx=tmp_lake_ctx)


def test_unknown_source_lists_the_known_ones(tmp_lake_ctx):
    with pytest.raises(ValueError, match="known sources"):
        core.ingest_one("nope", ctx=tmp_lake_ctx)
    with pytest.raises(ValueError, match="known sources"):
        core.check_one("nope", ctx=tmp_lake_ctx)


SMALL_CACHES = ("lmp_dam", "gas", "ghg", "load_fc", "ren_fc", "outages")


@pytest.fixture
def data_copy(tmp_ctx, tmp_path):
    """The six small production caches copied under a temporary data directory."""
    data = tmp_path / "data"
    data.mkdir()
    for name in SMALL_CACHES:
        src = core.source_path(registry.get(name), tmp_ctx)
        shutil.copy2(src, data / src.name)
    return dataclasses.replace(tmp_ctx, data_dir=data)


@pytest.mark.parametrize("name", SMALL_CACHES)
def test_check_one_passes_read_only_on_a_copy_of_each_small_cache(name, data_copy):
    path = core.source_path(registry.get(name), data_copy)
    before = (path.read_bytes(), path.stat().st_mtime_ns)
    os.chmod(path, 0o444)
    last = pd.to_datetime(pd.read_csv(path)["ts_utc"], utc=True).max()
    problems = core.check_one(name, ctx=data_copy, now=last.to_pydatetime())
    assert problems == [] or all(p.startswith("warn: ") for p in problems)
    assert [p for p in problems if "stale" in p] == []
    assert (path.read_bytes(), path.stat().st_mtime_ns) == before


def test_check_one_catches_a_crafted_gap_in_a_cache(data_copy):
    path = core.source_path(registry.get("lmp_dam"), data_copy)
    table = pd.read_csv(path, dtype=str)
    drop = table["ts_utc"] == "2026-08-20 15:00:00+00:00"
    assert drop.sum() == 1
    table[~drop].to_csv(path, index=False)
    problems = core.check_one("lmp_dam", ctx=data_copy, now=datetime(2026, 8, 29, tzinfo=UTC))
    assert problems == [
        "1 missing hourly stamp(s) in the trailing 45 days, first 2026-08-20 15:00:00+00:00"
    ]


def solar_rows(start: date, end: date) -> pd.DataFrame:
    """What a weather fetcher returns for [start, end): hourly rows per portfolio solar site."""
    idx = pd.date_range(
        pd.Timestamp(start, tz="UTC"), pd.Timestamp(end, tz="UTC"), freq="h", inclusive="left"
    )
    parts = []
    for site in ("desert_center", "mojave"):
        parts.append(
            pd.DataFrame(
                {
                    "valid_time_utc": idx.strftime("%Y-%m-%d %H:%M:%S+00:00"),
                    "site": site,
                    "shortwave_radiation": 100.0,
                    "direct_normal_irradiance": 200.0,
                    "diffuse_radiation": 50.0,
                    "temperature_2m": 20.0,
                    "wind_speed_10m": 3.0,
                }
            )
        )
    frame = pd.concat(parts)[list(schemas.RAW["resource_wx_solar"].columns)]
    return frame.sort_values(["valid_time_utc", "site"]).reset_index(drop=True)


def test_weather_window_source_fills_per_site_and_a_pinned_rerun_makes_no_request(
    tmp_lake_ctx, monkeypatch
):
    calls = []

    def fetch_solar_window(start, end, *, get=None):
        calls.append((start, end))
        return solar_rows(start, end)

    monkeypatch.setattr(resource_weather, "fetch_solar_window", fetch_solar_window)
    now = datetime(2024, 6, 10, 12, tzinfo=UTC)
    first = core.ingest_one(
        "resource_wx_solar", date(2023, 4, 1), date(2024, 6, 1), ctx=tmp_lake_ctx, now=now
    )
    assert first.ok and first.problems == [] and first.requests == 2  # 365-day chunks, oldest first
    assert calls == [(date(2023, 4, 1), date(2024, 3, 31)), (date(2024, 3, 31), date(2024, 6, 1))]
    path = tmp_lake_ctx.lake_raw_dir / "resource_weather" / "solar.csv"
    table = pd.read_csv(path, dtype=str)
    assert list(table.columns) == list(schemas.RAW["resource_wx_solar"].columns)
    assert len(table) == 2 * 427 * 24 and first.rows_after == len(table)
    assert first.max_ts_utc == "2024-05-31 23:00:00+00:00"
    assert core.check_one("resource_wx_solar", ctx=tmp_lake_ctx, now=now) == []
    before = path.read_bytes()
    calls.clear()
    again = core.ingest_one(
        "resource_wx_solar", date(2023, 4, 1), date(2024, 6, 1), ctx=tmp_lake_ctx, now=now
    )
    assert again.ok and again.requests == 0 and calls == [] and path.read_bytes() == before
    # A site missing from the file for a day is a reason to fetch that chunk again.
    hole = (table["site"] == "mojave") & table["valid_time_utc"].str.startswith("2024-02-02")
    table[~hole].to_csv(path, index=False)
    repaired = core.ingest_one(
        "resource_wx_solar", date(2023, 4, 1), date(2024, 6, 1), ctx=tmp_lake_ctx, now=now
    )
    assert repaired.ok and repaired.requests == 1 and repaired.rows_added == 24
    assert calls == [(date(2023, 4, 1), date(2024, 3, 31))]
    # Without a fetch stamp a refetch start uses rules (b) and (c) only: end - 16 here.
    assert core.refetch_start("resource_wx_solar", date(2024, 6, 8), ctx=tmp_lake_ctx) == date(
        2024, 5, 23
    )
