"""The command the README features, run end to end as a subprocess into a temporary derived
directory: `python -m caiso_platform simulate --type solar --mw 100 --site mojave` exits 0,
prints one settled row per supply strategy and year, lands the scenario as an ad hoc
resource, and leaves the main build's warehouse/target/ untouched."""

import os
import re
import subprocess
import sys

import pyarrow.parquet as pq
import pytest

from caiso_platform.paths import REPO_ROOT

pytestmark = pytest.mark.warehouse

ROW = re.compile(r"^\s*(curtail_negative|must_run)\s+(\d{4})\s+(True|False)\s")


def _snapshot(path):
    if not path.exists():
        return {}
    return {p.name: p.stat().st_mtime_ns for p in path.rglob("*") if p.is_file()}


def test_simulate_settles_a_named_site_into_a_temporary_directory(tmp_path):
    target = REPO_ROOT / "warehouse" / "target"
    main_db = REPO_ROOT / "warehouse" / "caiso.duckdb"
    before = _snapshot(target), main_db.stat().st_mtime_ns if main_db.exists() else None
    env = dict(os.environ, CAISO_DERIVED_DIR=str(tmp_path / "derived"))
    run = subprocess.run(
        [sys.executable, "-m", "caiso_platform", "simulate", "--type", "solar", "--mw", "100",
         "--site", "mojave"],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
    )  # fmt: skip
    assert run.returncode == 0, run.stdout[-3000:] + run.stderr[-3000:]
    rows = [ROW.match(line).groups() for line in run.stdout.splitlines() if ROW.match(line)]
    years = {s: sorted(y for st, y, _ in rows if st == s) for s in ("curtail_negative", "must_run")}
    assert years["curtail_negative"] and years["curtail_negative"] == years["must_run"], run.stdout
    assert len(rows) == 2 * len(set(years["must_run"])), run.stdout  # one row per strategy and year
    assert "corr_with_fleet_forecast" in run.stdout and "Limits:" in run.stdout
    adhoc = tmp_path / "derived" / "adhoc" / "solar_mojave_100mw"
    registry = pq.read_table(adhoc / "resources" / "resource_registry.parquet").to_pandas()
    assert registry["origin"].tolist() == ["adhoc"]
    assert registry["weather_model"].tolist() == ["ecmwf_ifs"]
    assert (adhoc / "adhoc.duckdb").exists() and (adhoc / "target" / "run_results.json").exists()
    # The ad hoc build has its own database file and target path: the main ones are untouched.
    after = _snapshot(target), main_db.stat().st_mtime_ns if main_db.exists() else None
    assert after == before
