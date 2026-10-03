"""The Flyte variant by local execution with a faked OASIS fetch: the backfill's windows, their
spacing and upsert, the refresh's artefact flow, the audit of the committed directory, a failing
fetch, the local cache, the launch plan's schedule and `pyflyte package`. Marker `flyte`: these
run only where flytekit is installed (Python < 3.13), under a redirected HOME."""

import shutil
import subprocess
import sys
from datetime import date, timedelta
from pathlib import Path

import pytest

flytekit = pytest.importorskip("flytekit")

from flytekit.types.directory import FlyteDirectory  # noqa: E402
from orch_fakes import NODE, CountingFetch  # noqa: E402

from caiso_platform import schemas  # noqa: E402
from caiso_platform.ingest import core, fmm  # noqa: E402
from caiso_platform.orchestration import flyte_workflows as fw  # noqa: E402
from caiso_platform.paths import REPO_ROOT  # noqa: E402

pytestmark = pytest.mark.flyte

COMMITTED = REPO_ROOT / "lake" / "raw" / "fmm_lmp"


@pytest.fixture(autouse=True)
def flyte_home(monkeypatch, tmp_path):
    """flytekit keeps its local cache under ~/.flyte: every test gets its own HOME, and the
    cache stays off except where a test switches it on."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("FLYTE_LOCAL_CACHE_ENABLED", "false")
    return home


@pytest.fixture(autouse=True)
def throttle(monkeypatch):
    """The core's OASIS throttle on a clock that stands still, recording every wait instead of
    sleeping: each fetch after the first then owes the full spacing, and no test sleeps."""
    waited: list[float] = []
    frozen = core.OasisThrottle(clock=lambda: 0.0, sleep=waited.append)
    monkeypatch.setattr(core, "THROTTLE", frozen)
    return waited


@pytest.fixture
def fetch(monkeypatch):
    counting = CountingFetch()
    monkeypatch.setattr(fmm, "fetch_window", counting)
    return counting


@pytest.fixture
def empty_base(tmp_path):
    base = tmp_path / "base"
    (base / NODE).mkdir(parents=True)
    (base / "known_gaps.csv").write_text("node,utc_date,n_intervals,recorded_at_utc\n")
    return base


@pytest.fixture
def committed_copy(tmp_path):
    copy = tmp_path / "fmm_lmp"
    shutil.copytree(COMMITTED, copy)
    return copy


def test_backfill_fetches_one_window_per_chunk_and_returns_the_upserted_directory(
    fetch, throttle, empty_base
):
    start, end, today = date(2026, 7, 1), date(2026, 8, 30), date(2026, 10, 2)  # 60 days
    out = fw.backfill_wf(start=start, end=end, base=FlyteDirectory(str(empty_base)), today=today)
    windows = [
        (start, start + timedelta(days=25)),
        (start + timedelta(days=25), start + timedelta(days=50)),
        (start + timedelta(days=50), end),
    ]
    assert fetch.calls == windows
    # The second and third windows waited the OASIS spacing behind the request before them.
    assert core.THROTTLE.min_seconds >= 5
    assert throttle == [core.THROTTLE.min_seconds] * 2
    raw = Path(out.download())
    assert sorted(p.name for p in raw.iterdir()) == [NODE, "known_gaps.csv"]
    rows = fmm.read_rows(raw / NODE)
    assert [p.name for p in fmm.year_files(raw / NODE)] == ["2026.csv"]
    assert len(rows) == 60 * 96
    assert rows["ts_utc"].is_unique and rows["ts_utc"].is_monotonic_increasing
    assert set(rows["fetched_at_utc"]) == {"2026-10-02 00:00:00+00:00"}
    assert not (empty_base / NODE / "2026.csv").exists()  # the input directory is untouched


def test_refresh_returns_the_summary_file_with_the_build_faked(fetch, committed_copy, monkeypatch):
    built = []
    monkeypatch.setattr(fw, "_run_build", lambda ctx: built.append(ctx))
    out = fw.refresh_wf(base=FlyteDirectory(str(committed_copy)), today=date(2026, 10, 2))
    assert len(built) == 1
    ctx = built[0]
    assert ctx.lake_raw_dir != REPO_ROOT / "lake" / "raw"
    assert (ctx.lake_raw_dir / "resource_weather" / "solar.csv").exists()
    assert fetch.calls and fetch.calls[-1][1] == date(2026, 10, 3)  # end = today + 1
    text = Path(out.download()).read_text()
    assert text.startswith("# Platform refresh (Flyte)")
    assert "warn: warehouse not built" in text  # the build was faked, the summary says so


def test_check_fmm_on_a_copy_of_the_committed_directory_reports_no_error(committed_copy):
    problems = fw.check_fmm(raw=FlyteDirectory(str(committed_copy)))
    assert [p for p in problems if not p.startswith("warn: ")] == []


def test_a_failing_fetch_propagates_in_local_execution(monkeypatch, empty_base):
    def boom(start, end, *, node=NODE, chunk=None):
        raise RuntimeError("OASIS request failed after retries: boom")

    monkeypatch.setattr(fmm, "fetch_window", boom)
    with pytest.raises(Exception, match="boom"):
        fw.backfill_wf(
            start=date(2026, 7, 1),
            end=date(2026, 7, 3),
            base=FlyteDirectory(str(empty_base)),
            today=date(2026, 10, 2),
        )


def test_a_closed_window_is_served_from_the_local_cache_on_a_second_run(
    fetch, empty_base, flyte_home, monkeypatch
):
    from flytekit.core.local_cache import LocalTaskCache

    monkeypatch.setenv("FLYTE_LOCAL_CACHE_ENABLED", "true")
    LocalTaskCache.clear()
    kw = dict(
        start=date(2026, 7, 1),
        end=date(2026, 8, 30),
        base=FlyteDirectory(str(empty_base)),
        today=date(2026, 10, 2),
    )
    fw.backfill_wf(**kw)
    assert len(fetch.calls) == 3
    out = fw.backfill_wf(**kw)
    assert len(fetch.calls) == 3  # zero fetch bodies executed
    assert len(fmm.read_rows(Path(out.download()) / NODE)) == 60 * 96
    assert (flyte_home / ".flyte" / "local-cache").is_dir()


def test_a_young_window_carries_today_and_is_fetched_again(
    fetch, empty_base, flyte_home, monkeypatch
):
    from flytekit.core.local_cache import LocalTaskCache

    monkeypatch.setenv("FLYTE_LOCAL_CACHE_ENABLED", "true")
    LocalTaskCache.clear()
    today = date(2026, 10, 2)
    young = (today - timedelta(days=schemas.RT_FINAL_AFTER_DAYS - 1), today)
    kw = dict(start=young[0], end=young[1], base=FlyteDirectory(str(empty_base)), today=today)
    fw.backfill_wf(**kw)
    fw.backfill_wf(**{**kw, "today": today + timedelta(days=1)})
    assert fetch.calls == [young, young]


def test_launch_plan_schedule_is_the_utc_cron():
    assert fw.refresh_lp.schedule.cron_schedule.schedule == "30 21 * * *"
    assert fw.refresh_lp.schedule.kickoff_time_input_arg == "kickoff_time"


def test_pyflyte_package_serialises_every_object(tmp_path):
    pyflyte = Path(sys.executable).parent / "pyflyte"
    out = subprocess.run(
        [
            str(pyflyte),
            "--pkgs",
            "caiso_platform.orchestration.flyte_workflows",
            "package",
            "--image",
            "caiso:dev",
            "-f",
            "-o",
            str(tmp_path / "caiso-flyte.tgz"),
        ],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
    )
    assert out.returncode == 0, out.stderr
    assert "caiso_platform_refresh" in out.stdout
    assert (tmp_path / "caiso-flyte.tgz").exists()
