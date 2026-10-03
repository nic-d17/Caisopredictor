"""The frozen driver on a package: its patches must reach a name that lives in a submodule
and change behaviour there. A patch applied to the shim alone would leave `caiso_dam.predict`
reading the real clock and the real fetchers, which is the failure the driver exists to
rule out; the miniature split exercises that mechanism before the real package exists."""

import proof_fixture
import pytest
from est_harness import run_cli, run_frozen

FROZEN = "2026-08-26T16:55:49+00:00"


@pytest.fixture
def split(tmp_path):
    shim, _package = proof_fixture.write_split(tmp_path / "split")
    snapshot = tmp_path / "wx_20260826T1655Z_2026-08-27.csv"
    snapshot.write_text("ts_utc,temperature_2m__mojave\n")
    return shim, snapshot


def test_without_the_driver_the_split_reaches_the_network_paths(split):
    shim, _ = split
    run = run_cli(shim, ["predict"], cwd=shim.parent)
    assert run.returncode != 0
    assert "[predict] WARNING: lag refresh failed" in run.stdout
    assert "Open-Meteo unreachable" in run.stderr


def test_driver_patches_reach_the_submodule(split):
    shim, snapshot = split
    run = run_frozen(shim, "predict", FROZEN, snapshot, [], cwd=shim.parent)
    assert run.returncode == 0, run.stderr
    assert run.stdout.splitlines() == [
        f"[predict] issued {FROZEN} lmp=data/lmp_TH_SP15_GEN-APND.csv "
        f"wx={snapshot} tz=America/Los_Angeles"
    ]
    reached = dict(
        line[len("[frozen] ") :].split(" -> ")
        for line in run.stderr.splitlines()
        if line.startswith("[frozen] ")
    )
    assert "caiso_dam.predict" in reached["pd"].split(", ")
    assert "caiso_dam.predict" in reached["_refresh_source"].split(", ")
    assert "caiso_dam.fetchers" in reached["fetch_dam_lmp"].split(", ")
    assert "caiso_dam.fetchers" in reached["fetch_weather_forecast"].split(", ")


def test_driver_refuses_a_target_no_module_defines(split, tmp_path):
    shim, snapshot = split
    text = shim.read_text().replace(
        "from caiso_dam.fetchers import _load_cache, fetch_dam_lmp, fetch_weather_forecast",
        "from caiso_dam.fetchers import _load_cache",
    )
    package_file = shim.parent / "caiso_dam" / "fetchers.py"
    package_file.write_text(
        package_file.read_text().replace("def fetch_weather_forecast", "def fetch_weather")
    )
    predict_file = shim.parent / "caiso_dam" / "predict.py"
    predict_file.write_text(
        predict_file.read_text().replace("fetch_weather_forecast", "fetch_weather")
    )
    shim.write_text(text)
    run = run_frozen(shim, "predict", FROZEN, snapshot, [], cwd=shim.parent)
    assert run.returncode != 0
    assert "no loaded forecaster module defines 'fetch_weather_forecast'" in run.stderr
