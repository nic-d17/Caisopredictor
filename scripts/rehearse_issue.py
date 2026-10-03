#!/usr/bin/env python3
"""Rehearse a forecast issue with two versions of the forecaster and compare them.

    python scripts/rehearse_issue.py --base <checkout> --candidate <checkout> --work <dir> \\
        [--pause 30] [--evaluate-date YYYY-MM-DD]
    python scripts/rehearse_issue.py --offline --candidate <checkout> --work <dir> \\
        [--base <checkout>]

The data of both runs comes from the candidate checkout: its `data/` and `forecasts/` are
copied twice (trees A and B), `models/` is linked, so the base contributes code only. Then
`predict` and `evaluate --date <day>` run with the base's script on A, after a pause with the
candidate's script on B, and three checks decide:

1. the six CAISO-backed caches of A and B are byte-identical (the weather caches are
   compared and reported but not required: a model run can land between the two runs);
2. both logs carry the same `[predict] using <kind> bundle (N features)` line and no line
   containing `WARNING` (a failed refresh is a warning and a stale cache, so a green run
   with a plausible forecast is exactly what a broken fetch path produces);
3. A's forecast, the file named in A's `[predict] saved <csv> and <png>` line (after the
   morning issue it is a `.reissue-<stamp>Z` file, never the plain name), is reproduced byte
   for byte by the candidate run offline through the frozen driver on A's caches and A's
   weather snapshot, with the clock at the file's `issued_at_utc` and the output in a fresh
   directory (in A's own directory a run in the same minute would overwrite A's file and
   compare the candidate with itself).

Meant for the afternoon, after the day-ahead results are published, so both runs see the same
data; `evaluate` scores today by default because tomorrow's actuals are not out yet and
today's were scored this morning, so a re-run replaces its rows. `--offline` drives both sides
through the frozen driver on the committed data, with no network: the self-check of the
mechanics. Standard library only: the environment of the issue path has nothing else.
"""

from __future__ import annotations

import argparse
import csv
import re
import shutil
import subprocess
import sys
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

LA_TZ = ZoneInfo("America/Los_Angeles")
NODE = "TH_SP15_GEN-APND"
CAISO_CACHES = [
    f"lmp_{NODE}.csv",
    "gas_socal_citygate.csv",
    "ghg_allowance.csv",
    "load_fc_2da.csv",
    "ren_fc_dam_SP15.csv",
    "outages_daily.csv",
]
WEATHER_CACHES = ["weather_prevrun.csv"]
SAVED_LINE = re.compile(r"^\[predict\] saved (?P<csv>\S+) and (?P<png>\S+)$", re.MULTILINE)
SNAPSHOT_LINE = re.compile(r"^\[predict\] weather snapshot -> (?P<path>\S+)$", re.MULTILINE)
BUNDLE_LINE = re.compile(r"^\[predict\] using \w+ bundle \(\d+ features\)$", re.MULTILINE)
SNAPSHOT_NAME = re.compile(r"wx_(\d{4})(\d{2})(\d{2})T(\d{2})(\d{2})Z_(\d{4}-\d{2}-\d{2})\.csv")
DRIVER = Path("tests", "estimator", "est_frozen_driver.py")


class RunError(RuntimeError):
    pass


def _run(cmd: list[str], cwd: Path, log_path: Path) -> str:
    """Run a forecaster command, keep its stdout as the log, append stderr for diagnosis."""
    proc = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True)
    log_path.write_text(proc.stdout + ("\n--- stderr ---\n" + proc.stderr if proc.stderr else ""))
    if proc.returncode != 0:
        tail = (proc.stderr or proc.stdout).strip().splitlines()[-3:]
        raise RunError(f"{' '.join(cmd[2:])} exited {proc.returncode}: {' | '.join(tail)}")
    return proc.stdout


class LiveRunner:
    """Runs the forecaster for real: OASIS and Open-Meteo are called."""

    def __init__(self, logs: Path):
        self.logs = logs

    def predict(self, script: Path, tree: Path) -> str:
        return _run(
            [sys.executable, "-u", str(script), "predict"],
            tree,
            self.logs / f"{tree.name}.predict.log",
        )

    def evaluate(self, script: Path, tree: Path, day: str) -> str:
        return _run(
            [sys.executable, "-u", str(script), "evaluate", "--date", day],
            tree,
            self.logs / f"{tree.name}.evaluate.log",
        )

    def frozen_predict(
        self, script: Path, tree: Path, now_utc: str, snapshot: Path, out_dir: Path
    ) -> str:
        driver = script.parent / DRIVER
        cmd = [
            sys.executable,
            "-u",
            str(driver),
            "--script",
            str(script),
            "--now",
            now_utc,
            "--snapshot",
            str(snapshot),
            "--",
            "--out-dir",
            str(out_dir),
            "predict",
        ]
        return _run(cmd, tree, self.logs / f"{tree.name}.frozen.log")


class FrozenRunner(LiveRunner):
    """Both sides through the frozen driver on the committed data: no network."""

    def __init__(self, logs: Path, snapshot_name: str, now_utc: str):
        super().__init__(logs)
        self.snapshot_name = snapshot_name
        self.now_utc = now_utc

    def predict(self, script: Path, tree: Path) -> str:
        snapshot = tree / "data" / "wx_snapshots" / self.snapshot_name
        driver = script.parent / DRIVER
        cmd = [
            sys.executable,
            "-u",
            str(driver),
            "--script",
            str(script),
            "--now",
            self.now_utc,
            "--snapshot",
            str(snapshot),
            "--",
            "predict",
        ]
        return _run(cmd, tree, self.logs / f"{tree.name}.predict.log")

    def evaluate(self, script: Path, tree: Path, day: str) -> str:
        driver = script.parent / DRIVER
        cmd = [
            sys.executable,
            "-u",
            str(driver),
            "--script",
            str(script),
            "--now",
            self.now_utc,
            "--",
            "evaluate",
            "--date",
            day,
        ]
        return _run(cmd, tree, self.logs / f"{tree.name}.evaluate.log")


def make_tree(source: Path, dest: Path) -> Path:
    """A working directory with the candidate's data and forecasts copied, models linked."""
    if dest.exists():
        shutil.rmtree(dest)
    dest.mkdir(parents=True)
    shutil.copytree(source / "data", dest / "data")
    shutil.copytree(source / "forecasts", dest / "forecasts")
    (dest / "models").symlink_to((source / "models").resolve(), target_is_directory=True)
    shutil.copy2(source / "routing.json", dest / "routing.json")
    return dest


def newest_snapshot(data_dir: Path) -> tuple[str, str, str]:
    """(name, instant, target) of the newest weather snapshot; the instant is its minute."""
    names = sorted(p.name for p in (data_dir / "wx_snapshots").glob("wx_*.csv"))
    if not names:
        raise RunError(f"no weather snapshot under {data_dir / 'wx_snapshots'}")
    y, m, d, hh, mm, target = SNAPSHOT_NAME.fullmatch(names[-1]).groups()
    return names[-1], f"{y}-{m}-{d}T{hh}:{mm}:00+00:00", target


def last_scored_day(tree: Path) -> str:
    """The newest delivery day with a saved forecast whose actuals the LMP cache covers in
    full: the offline evaluate target."""
    with (tree / "data" / f"lmp_{NODE}.csv").open("rb") as fh:
        fh.seek(0, 2)
        size = fh.tell()
        fh.seek(max(0, size - 4096))
        last = fh.read().decode().strip().splitlines()[-1]
    last_utc = datetime.fromisoformat(last.split(",", 1)[0])
    last_pt = last_utc.astimezone(LA_TZ)
    complete_through = last_pt.date() if last_pt.hour == 23 else last_pt.date() - timedelta(days=1)
    issued = sorted(p.name[-14:-4] for p in (tree / "forecasts").glob(f"dam_{NODE}_????-??-??.csv"))
    scorable = [d for d in issued if date.fromisoformat(d) <= complete_through]
    if not scorable:
        raise RunError("no saved forecast has complete actuals in the LMP cache")
    return scorable[-1]


def issued_at(csv_path: Path) -> str:
    with csv_path.open(newline="") as fh:
        row = next(csv.DictReader(fh))
    return row["issued_at_utc"]


def check_caches(a: Path, b: Path) -> tuple[bool, str]:
    differing = [
        n for n in CAISO_CACHES if (a / "data" / n).read_bytes() != (b / "data" / n).read_bytes()
    ]
    same = {
        n: (a / "data" / n).read_bytes() == (b / "data" / n).read_bytes() for n in WEATHER_CACHES
    }
    weather = ", ".join(f"{n}: {'identical' if ok else 'differs'}" for n, ok in same.items())
    if differing:
        return False, f"CAISO caches differ between A and B: {differing} ({weather})"
    return True, f"six CAISO caches identical ({weather})"


def check_logs(log_a: str, log_b: str) -> tuple[bool, str]:
    bundle_a, bundle_b = BUNDLE_LINE.findall(log_a), BUNDLE_LINE.findall(log_b)
    warnings = [ln for ln in (log_a + log_b).splitlines() if "WARNING" in ln]
    if warnings:
        return False, f"a run warned: {warnings[0]!r}"
    if len(bundle_a) != 1 or bundle_a != bundle_b:
        return False, f"bundle lines differ: A {bundle_a}, B {bundle_b}"
    return True, f"both runs logged {bundle_a[0]!r}, no WARNING"


def check_reproduction(
    runner, candidate: Path, tree_a: Path, log_a: str, out_dir: Path
) -> tuple[bool, str]:
    saved = SAVED_LINE.findall(log_a)
    snapshot = SNAPSHOT_LINE.findall(log_a)
    if len(saved) != 1 or len(snapshot) != 1:
        return False, "A's log lacks a single '[predict] saved' or 'weather snapshot' line"
    forecast = tree_a / saved[0][0]
    stamp = issued_at(forecast)
    if out_dir.exists():
        shutil.rmtree(out_dir)
    out_dir.mkdir(parents=True)
    log = runner.frozen_predict(
        candidate / "caiso_dam_estimator.py", tree_a, stamp, tree_a / snapshot[0], out_dir
    )
    produced = SAVED_LINE.findall(log)
    if len(produced) != 1:
        return False, "the frozen run did not log a single '[predict] saved' line"
    reproduced = Path(produced[0][0])
    reproduced = reproduced if reproduced.is_absolute() else tree_a / reproduced
    if reproduced.read_bytes() != forecast.read_bytes():
        return (
            False,
            f"candidate's frozen run differs from A's issue {forecast.name} (clock {stamp})",
        )
    return True, f"candidate reproduces A's issue {forecast.name} byte for byte (clock {stamp})"


def rehearse(
    base: Path, candidate: Path, work: Path, runner, *, pause: float, evaluate_date: str
) -> int:
    work.mkdir(parents=True, exist_ok=True)
    tree_a, tree_b = make_tree(candidate, work / "A"), make_tree(candidate, work / "B")
    base_script, cand_script = base / "caiso_dam_estimator.py", candidate / "caiso_dam_estimator.py"
    print(f"[rehearsal] base {base_script} on A, candidate {cand_script} on B")
    print(f"[rehearsal] evaluate --date {evaluate_date}")
    try:
        log_a = runner.predict(base_script, tree_a)
        runner.evaluate(base_script, tree_a, evaluate_date)
        if pause:
            print(f"[rehearsal] pausing {pause:g} s before the candidate run")
            time.sleep(pause)
        log_b = runner.predict(cand_script, tree_b)
        runner.evaluate(cand_script, tree_b, evaluate_date)
    except RunError as e:
        print(f"[rehearsal] FAIL: {e}")
        return 1
    results = [check_caches(tree_a, tree_b), check_logs(log_a, log_b)]
    try:
        results.append(check_reproduction(runner, candidate, tree_a, log_a, work / "check3"))
    except RunError as e:
        results.append((False, f"frozen run failed: {e}"))
    for i, (ok, message) in enumerate(results, 1):
        print(f"[rehearsal] check {i} {'PASS' if ok else 'FAIL'}: {message}")
    return 0 if all(ok for ok, _ in results) else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--base", type=Path, help="checkout whose code runs on tree A")
    parser.add_argument(
        "--candidate", type=Path, required=True, help="checkout whose code and data run on tree B"
    )
    parser.add_argument(
        "--work", type=Path, required=True, help="directory for the two trees and the logs"
    )
    parser.add_argument("--pause", type=float, default=30.0, help="seconds between the two runs")
    parser.add_argument(
        "--evaluate-date", default=None, help="delivery day to score (default: today, Pacific)"
    )
    parser.add_argument(
        "--offline", action="store_true", help="both sides through the frozen driver, no network"
    )
    args = parser.parse_args(argv)
    candidate = args.candidate.resolve()
    base = (args.base or candidate).resolve()
    if not args.offline and args.base is None:
        parser.error("--base is required unless --offline")
    work = args.work.resolve()
    logs = work / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    if args.offline:
        name, now_utc, _target = newest_snapshot(candidate / "data")
        runner = FrozenRunner(logs, name, now_utc)
        evaluate_date = args.evaluate_date or last_scored_day(candidate)
        pause = 0.0
    else:
        runner = LiveRunner(logs)
        evaluate_date = args.evaluate_date or datetime.now(tz=LA_TZ).date().isoformat()
        pause = args.pause
    return rehearse(base, candidate, work, runner, pause=pause, evaluate_date=evaluate_date)


if __name__ == "__main__":
    sys.exit(main())
