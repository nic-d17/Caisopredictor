"""The issue rehearsal (`scripts/rehearse_issue.py`): its three checks on a fake runner that
writes canned outputs, each passing and each failing on a crafted difference; the case where
the morning issue already exists, so A's forecast is the `.reissue-<stamp>Z` file named in
the log and the frozen re-run is pointed at that file's clock; and the `--offline` self-check
through the frozen driver on the committed data."""

import importlib.util
import subprocess
import sys
from pathlib import Path

import pytest
from est_harness import REPO_ROOT

SCRIPT = REPO_ROOT / "scripts" / "rehearse_issue.py"
NODE = "TH_SP15_GEN-APND"
TARGET = "2026-10-03"
SNAPSHOT = f"wx_20261002T1640Z_{TARGET}.csv"
FORECAST_HEADER = "interval_start_pt,he_pt,p10,p50,p90,issued_at_utc,model_gen\n"


@pytest.fixture(scope="module")
def rehearsal():
    spec = importlib.util.spec_from_file_location("rehearse_issue", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def checkouts(tmp_path):
    """A base and a candidate checkout with a tiny data set: six CAISO caches, one weather
    cache, one snapshot, one earlier forecast, and models/ plus routing.json."""
    out = {}
    for name in ("base", "candidate"):
        root = tmp_path / name
        (root / "data" / "wx_snapshots").mkdir(parents=True)
        (root / "forecasts").mkdir()
        (root / "models").mkdir()
        (root / "caiso_dam_estimator.py").write_text(f"# {name}\n")
        (root / "routing.json").write_text("{}\n")
        for cache in [
            f"lmp_{NODE}.csv",
            "gas_socal_citygate.csv",
            "ghg_allowance.csv",
            "load_fc_2da.csv",
            "ren_fc_dam_SP15.csv",
            "outages_daily.csv",
            "weather_prevrun.csv",
        ]:
            (root / "data" / cache).write_text(f"ts_utc,{cache}\n2026-10-01 00:00:00+00:00,1.0\n")
        (root / "data" / "wx_snapshots" / SNAPSHOT).write_text("ts_utc,t\n")
        (root / "forecasts" / f"dam_{NODE}_2026-10-02.csv").write_text(FORECAST_HEADER)
        out[name] = root
    return out


def _forecast(stamp: str, p50: str = "40.00") -> str:
    return FORECAST_HEADER + f"{TARGET} 00:00,1,30.00,{p50},50.00,{stamp},fcst@2026-04-05+wf\n"


class FakeRunner:
    """Writes what a real run would leave behind: the forecast (plain or re-issue name, as
    `_emit_forecast` decides), the snapshot line, the bundle line, and optionally a changed
    cache or a warning on tree B; the frozen run writes the candidate's reproduction."""

    def __init__(self, *, b_cache=None, b_warning=False, b_bundle=None, frozen_p50="40.00"):
        self.b_cache, self.b_warning, self.b_bundle, self.frozen_p50 = (
            b_cache,
            b_warning,
            b_bundle,
            frozen_p50,
        )
        self.frozen_calls = []

    def predict(self, script: Path, tree: Path) -> str:
        stamp = "2026-10-02T16:41:07+00:00"
        stem = f"dam_{NODE}_{TARGET}"
        csv = tree / "forecasts" / f"{stem}.csv"
        if csv.exists():  # the morning issue is kept; this run is a re-issue
            csv = tree / "forecasts" / f"{stem}.reissue-20261002T1641Z.csv"
        csv.write_text(_forecast(stamp))
        bundle = (
            self.b_bundle if (tree.name == "B" and self.b_bundle) else "near bundle (39 features)"
        )
        lines = [
            f"[predict] weather snapshot -> data/wx_snapshots/{SNAPSHOT}",
            f"[predict] using {bundle}",
        ]
        if tree.name == "B" and self.b_warning:
            lines.append("[predict] WARNING: fuel refresh failed (boom); using cached data")
        if tree.name == "B" and self.b_cache:
            (tree / "data" / self.b_cache).write_text("ts_utc,x\n2026-10-02 00:00:00+00:00,2.0\n")
        lines.append(f"[predict] saved forecasts/{csv.name} and forecasts/{csv.stem}.png")
        return "\n".join(lines) + "\n"

    def evaluate(self, script: Path, tree: Path, day: str) -> str:
        return f"[evaluate] {day}: MAE 1.00\n"

    def frozen_predict(self, script, tree, now_utc, snapshot, out_dir) -> str:
        self.frozen_calls.append((script, tree, now_utc, snapshot, out_dir))
        csv = out_dir / f"dam_{NODE}_{TARGET}.csv"
        csv.write_text(_forecast(now_utc, self.frozen_p50))
        return f"[predict] saved {csv} and {csv.with_suffix('.png')}\n"


def _rehearse(rehearsal, checkouts, runner, tmp_path, capsys):
    code = rehearsal.rehearse(
        checkouts["base"],
        checkouts["candidate"],
        tmp_path / "work",
        runner,
        pause=0,
        evaluate_date="2026-10-02",
    )
    return code, capsys.readouterr().out


def test_all_three_checks_pass_and_the_base_contributes_code_only(
    rehearsal, checkouts, tmp_path, capsys
):
    (checkouts["base"] / "data" / "ghg_allowance.csv").write_text("ts_utc,ghg\nbase-only\n")
    code, out = _rehearse(rehearsal, checkouts, FakeRunner(), tmp_path, capsys)
    assert code == 0, out
    assert "check 1 PASS: six CAISO caches identical (weather_prevrun.csv: identical)" in out
    assert (
        "check 2 PASS: both runs logged '[predict] using near bundle (39 features)', no WARNING"
        in out
    )
    assert "check 3 PASS: candidate reproduces A's issue" in out
    work = tmp_path / "work"
    assert (
        (work / "A" / "data" / "ghg_allowance.csv")
        .read_text()
        .startswith("ts_utc,ghg_allowance.csv")
    )
    assert (work / "A" / "models").is_symlink() and (
        work / "B" / "forecasts" / f"dam_{NODE}_2026-10-02.csv"
    ).exists()


def test_a_differing_caiso_cache_fails_check_1(rehearsal, checkouts, tmp_path, capsys):
    code, out = _rehearse(
        rehearsal, checkouts, FakeRunner(b_cache="load_fc_2da.csv"), tmp_path, capsys
    )
    assert code == 1
    assert "check 1 FAIL: CAISO caches differ between A and B: ['load_fc_2da.csv']" in out


def test_a_differing_weather_cache_is_reported_not_failed(rehearsal, checkouts, tmp_path, capsys):
    code, out = _rehearse(
        rehearsal, checkouts, FakeRunner(b_cache="weather_prevrun.csv"), tmp_path, capsys
    )
    assert code == 0
    assert "check 1 PASS: six CAISO caches identical (weather_prevrun.csv: differs)" in out


def test_a_warning_fails_check_2(rehearsal, checkouts, tmp_path, capsys):
    code, out = _rehearse(rehearsal, checkouts, FakeRunner(b_warning=True), tmp_path, capsys)
    assert code == 1
    assert "check 2 FAIL: a run warned: '[predict] WARNING: fuel refresh failed" in out


def test_a_different_bundle_fails_check_2(rehearsal, checkouts, tmp_path, capsys):
    code, out = _rehearse(
        rehearsal, checkouts, FakeRunner(b_bundle="far bundle (31 features)"), tmp_path, capsys
    )
    assert code == 1
    assert "check 2 FAIL: bundle lines differ" in out


def test_a_different_reproduction_fails_check_3(rehearsal, checkouts, tmp_path, capsys):
    code, out = _rehearse(rehearsal, checkouts, FakeRunner(frozen_p50="40.01"), tmp_path, capsys)
    assert code == 1
    assert "check 3 FAIL: candidate's frozen run differs from A's issue" in out


def test_existing_morning_issue_makes_the_reissue_file_the_one_compared(
    rehearsal, checkouts, tmp_path, capsys
):
    for root in checkouts.values():
        (root / "forecasts" / f"dam_{NODE}_{TARGET}.csv").write_text(
            _forecast("2026-10-02T15:41:07+00:00", "39.00")
        )
    runner = FakeRunner()
    code, out = _rehearse(rehearsal, checkouts, runner, tmp_path, capsys)
    assert code == 0, out
    assert (
        f"reproduces A's issue dam_{NODE}_{TARGET}.reissue-20261002T1641Z.csv byte for byte" in out
    )
    script, tree, now_utc, snapshot, out_dir = runner.frozen_calls[0]
    assert script == checkouts["candidate"] / "caiso_dam_estimator.py"
    assert tree == tmp_path / "work" / "A"
    assert now_utc == "2026-10-02T16:41:07+00:00"  # the re-issue's clock, not the morning issue's
    assert snapshot == tree / "data" / "wx_snapshots" / SNAPSHOT
    assert out_dir == tmp_path / "work" / "check3" and not any(out_dir.glob("*.reissue-*"))
    morning = (tree / "forecasts" / f"dam_{NODE}_{TARGET}.csv").read_text()
    assert "2026-10-02T15:41:07+00:00" in morning  # the morning issue was left alone


def test_a_failed_run_is_reported_and_fails(rehearsal, checkouts, tmp_path, capsys):
    class Failing(FakeRunner):
        def evaluate(self, script, tree, day):
            raise rehearsal.RunError("evaluate --date x exited 1: No DAM actuals")

    code, out = _rehearse(rehearsal, checkouts, Failing(), tmp_path, capsys)
    assert code == 1 and "[rehearsal] FAIL: evaluate --date x exited 1" in out


def test_last_scored_day_is_the_newest_forecast_with_complete_actuals(rehearsal, tmp_path):
    tree = tmp_path / "t"
    (tree / "data").mkdir(parents=True)
    (tree / "forecasts").mkdir()
    for day in ("2026-08-26", "2026-08-27", "2026-08-28"):
        (tree / "forecasts" / f"dam_{NODE}_{day}.csv").write_text(FORECAST_HEADER)
    lmp = tree / "data" / f"lmp_{NODE}.csv"
    lmp.write_text("ts_utc,lmp,mcc\n2026-08-28 23:00:00+00:00,1,0\n")  # 16:00 PT: 08-28 incomplete
    assert rehearsal.last_scored_day(tree) == "2026-08-27"
    lmp.write_text("ts_utc,lmp,mcc\n2026-08-29 06:00:00+00:00,1,0\n")  # 23:00 PT: 08-28 complete
    assert rehearsal.last_scored_day(tree) == "2026-08-28"


def test_offline_self_check_passes_on_the_committed_data(tmp_path):
    run = subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "--offline",
            "--candidate",
            str(REPO_ROOT),
            "--work",
            str(tmp_path / "work"),
        ],
        capture_output=True,
        text=True,
        cwd=REPO_ROOT,
        timeout=900,
    )
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.count("PASS") == 3
    assert ".reissue-" in run.stdout  # the newest snapshot's target already has an issue
