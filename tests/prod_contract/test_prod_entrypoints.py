"""The production runners' entry points exist under the names they are started by, and the
raw files they append to keep their headers. Both runners clone `main` and run from the
clone root: the Prefect deployment loads `flows.py:caiso_daily_loop`, GitHub Actions runs
`bash daily_loop.sh`, and both end in `python caiso_dam_estimator.py`."""

import json
import subprocess

import pytest
from est_harness import REPO_ROOT

ENTRY_POINTS = [
    "flows.py",
    "daily_loop.py",
    "daily_loop.sh",
    "caiso_dam_estimator.py",
    "requirements.txt",
    "routing.json",
    "prefect.yaml",
    ".github/workflows/daily.yml",
]
HEADERS = REPO_ROOT / "tests" / "prod_contract" / "csv_headers.json"


@pytest.mark.parametrize("name", ENTRY_POINTS)
def test_entry_point_exists(name):
    assert (REPO_ROOT / name).is_file(), name


def test_daily_loop_shell_script_parses():
    run = subprocess.run(
        ["bash", "-n", "daily_loop.sh"], cwd=REPO_ROOT, capture_output=True, text=True
    )
    assert run.returncode == 0, run.stderr


def test_daily_loop_shell_script_runs_the_python_loop():
    text = (REPO_ROOT / "daily_loop.sh").read_text()
    assert 'exec "$PY" -u daily_loop.py' in text


def _recorded_headers() -> dict[str, str]:
    return json.loads(HEADERS.read_text())


def test_header_file_covers_the_caches_and_the_scorecards():
    recorded = _recorded_headers()
    for name in (
        "data/lmp_TH_SP15_GEN-APND.csv",
        "data/gas_socal_citygate.csv",
        "data/ghg_allowance.csv",
        "data/load_fc_2da.csv",
        "data/ren_fc_dam_SP15.csv",
        "data/outages_daily.csv",
        "data/weather_prevrun.csv",
        "data/weather_histfcst.csv",
        "data/weather_history.csv",
        "forecasts/scorecard.csv",
        "forecasts/reissues.csv",
    ):
        assert name in recorded, name


@pytest.mark.parametrize("name", sorted(_recorded_headers()))
def test_csv_header_is_unchanged(name):
    # The keys of the recorded file are iterated, never the directories: production adds a
    # weather snapshot and a forecast CSV every day, and those are not under test here.
    path = REPO_ROOT / name
    assert path.is_file(), f"{name} was removed"
    with path.open("rb") as fh:
        header = fh.readline().decode("utf-8").rstrip("\r\n")
    assert header == _recorded_headers()[name], name
