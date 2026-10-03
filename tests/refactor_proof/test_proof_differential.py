"""The differential suite: the root script against the frozen reference copy, run the way
production runs them (subprocesses on the same inputs, one thread, sockets blocked), with
byte-identical stdout and output files required.

The golden master is the reference program itself, not recorded files: both sides run on the
committed data in the same interpreter, so nothing rots and the macOS-versus-Linux question
never arises. Every offline subcommand is covered over ranges long enough to exercise
recentering, the spring-forward and fall-back days and the ERA5 branch; `predict` and
`evaluate` run through the frozen driver on copied trees. `selftest` is marked slow."""

import re

import pytest
from est_harness import (
    CANDIDATE,
    REFERENCE,
    REPO_ROOT,
    assert_same_run,
    copied_tree,
    read_only_tree,
    run_cli,
    run_frozen,
    saved_forecast_paths,
    script_copy,
)

SUBCOMMANDS = ["fetch", "train", "predict", "evaluate", "backtest", "compare", "replay", "selftest"]
SNAPSHOT_NAME = re.compile(r"wx_(\d{4})(\d{2})(\d{2})T(\d{2})(\d{2})Z_(\d{4}-\d{2}-\d{2})\.csv")
EVALUATE_CLOCK = "2026-08-28T00:51:00+00:00"
EVALUATE_DATES = ["2026-07-06", "2026-07-08", "2026-08-09", "2026-08-27"]
NODE = "TH_SP15_GEN-APND"

READ_ONLY_CASES = {
    "replay_k1": (
        ["replay", "--start", "2026-03-01", "--end", "2026-07-04", "--k", "1"],
        ["forecasts/replay_k1_2026-03-01_2026-07-04.csv"],
    ),
    "replay_k3": (
        ["replay", "--start", "2026-03-01", "--end", "2026-07-04", "--k", "3"],
        ["forecasts/replay_k3_2026-03-01_2026-07-04.csv"],
    ),
    "replay_k7": (
        ["replay", "--start", "2026-06-01", "--end", "2026-08-20", "--k", "7"],
        ["forecasts/replay_k7_2026-06-01_2026-08-20.csv"],
    ),
    "replay_dst": (
        ["replay", "--start", "2025-10-20", "--end", "2025-11-16", "--k", "1"],
        ["forecasts/replay_k1_2025-10-20_2025-11-16.csv"],
    ),
    "replay_era5": (
        [
            "--weather-source",
            "era5",
            "replay",
            "--start",
            "2026-05-01",
            "--end",
            "2026-06-20",
            "--k",
            "1",
        ],
        ["forecasts/replay_k1_2026-05-01_2026-06-20.csv"],
    ),
    "compare": (["compare"], []),
}


@pytest.fixture(scope="module")
def reference_script(tmp_path_factory):
    return script_copy(tmp_path_factory.mktemp("reference"), REFERENCE)


def _run_both(reference_script, tmp_path, argv, make_tree):
    ref_dir = make_tree(tmp_path / "reference")
    cand_dir = make_tree(tmp_path / "candidate")
    ref = run_cli(reference_script, argv, ref_dir)
    cand = run_cli(CANDIDATE, argv, cand_dir)
    return ref, cand, ref_dir, cand_dir


@pytest.mark.parametrize("case", list(READ_ONLY_CASES))
def test_read_only_command(reference_script, tmp_path, case):
    argv, files = READ_ONLY_CASES[case]
    ref, cand, ref_dir, cand_dir = _run_both(reference_script, tmp_path, argv, read_only_tree)
    assert_same_run(ref, cand, ref_dir, cand_dir, files)


def test_backtest(reference_script, tmp_path):
    # backtest rewrites routing.json in its cwd; decided_at is the clock, everything else is data.
    ref, cand, ref_dir, cand_dir = _run_both(
        reference_script, tmp_path, ["backtest"], read_only_tree
    )
    assert_same_run(
        ref,
        cand,
        ref_dir,
        cand_dir,
        ["routing.json", "forecasts/horizon_curve.png"],
        json_ignore=("decided_at",),
    )


@pytest.mark.parametrize("argv", [["--help"], *([sub, "--help"] for sub in SUBCOMMANDS)], ids=str)
def test_help(reference_script, tmp_path, argv):
    ref, cand, ref_dir, cand_dir = _run_both(reference_script, tmp_path, argv, read_only_tree)
    assert_same_run(ref, cand, ref_dir, cand_dir, [])


def newest_snapshot() -> tuple[str, str, str]:
    """(file name, frozen instant, target) of the newest weather snapshot whose target was
    issued: the instant is the minute in the file name, so the case follows production as it
    appends snapshots. A snapshot without an issue (a run that failed after saving it) is
    skipped in favour of the previous one."""
    names = sorted(p.name for p in (REPO_ROOT / "data" / "wx_snapshots").glob("wx_*.csv"))
    issued = [
        n for n in names if (REPO_ROOT / "forecasts" / f"dam_{NODE}_{n[-14:-4]}.csv").is_file()
    ]
    name = (issued or names)[-1]
    y, m, d, hh, mm, target = SNAPSHOT_NAME.fullmatch(name).groups()
    return name, f"{y}-{m}-{d}T{hh}:{mm}:00+00:00", target


def test_frozen_predict(reference_script, tmp_path):
    name, now, target = newest_snapshot()
    ref_dir, cand_dir = copied_tree(tmp_path / "reference"), copied_tree(tmp_path / "candidate")
    # A fresh, empty --out-dir on each side: with the morning issue already in forecasts/,
    # _emit_forecast would otherwise write a .reissue-<stamp>Z file, and a second run in the
    # same minute would overwrite it, so the forecast CSV is only well defined here.
    ref = run_frozen(
        reference_script,
        "predict",
        now,
        ref_dir / "data" / "wx_snapshots" / name,
        ["--out-dir", "issue"],
        ref_dir,
    )
    cand = run_frozen(
        CANDIDATE,
        "predict",
        now,
        cand_dir / "data" / "wx_snapshots" / name,
        ["--out-dir", "issue"],
        cand_dir,
    )
    assert ref.returncode == 0, ref.stderr
    csv, png = saved_forecast_paths(ref.stdout)
    assert csv == f"issue/dam_{NODE}_{target}.csv", csv
    assert_same_run(ref, cand, ref_dir, cand_dir, [csv, png])


def test_frozen_evaluate(reference_script, tmp_path):
    ref_dir, cand_dir = copied_tree(tmp_path / "reference"), copied_tree(tmp_path / "candidate")
    for day in EVALUATE_DATES:
        ref = run_frozen(
            reference_script, "evaluate", EVALUATE_CLOCK, None, ["--date", day], ref_dir
        )
        cand = run_frozen(CANDIDATE, "evaluate", EVALUATE_CLOCK, None, ["--date", day], cand_dir)
        assert_same_run(
            ref, cand, ref_dir, cand_dir, ["forecasts/scorecard.csv", "forecasts/reissues.csv"]
        )


@pytest.mark.slow
def test_selftest(reference_script, tmp_path):
    ref, cand, ref_dir, cand_dir = _run_both(
        reference_script, tmp_path, ["selftest"], read_only_tree
    )
    assert_same_run(ref, cand, ref_dir, cand_dir, [])
