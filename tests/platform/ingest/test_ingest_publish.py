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
