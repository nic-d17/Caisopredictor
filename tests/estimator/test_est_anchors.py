"""Production anchors: the forecaster reproduces its own committed outputs.

The expectations are production artifacts at ANCHOR_COMMIT, not recorded golden files, so
there is nothing to rot: the forecast CSV it issued for 2026-08-27, its scorecard and
re-issue table, its routing decision, and a replay over a closed window. They run on a
`git archive` of that commit's `data/`, `models/`, `forecasts/` and `routing.json`
(`anchor_tree`), because the walk-forward layer reads trailing caches and only the last
issue before a cache snapshot reproduces exactly on it. The replay anchor runs on the
anchor data and on the current data and requires equality: the caches are append-only and
a closed window must not move when production appends days.

On the first intentional change to the forecaster (new features, a retrain) the anchors
are re-pointed, not loosened: set ANCHOR_COMMIT in est_harness.py to a commit containing an
issue made by the new code, and ISSUE_SNAPSHOT, ISSUE_CLOCK and ISSUE_TARGET below to that
issue's snapshot name, its `issued_at_utc` and its delivery date. EVALUATE_DATES must be
delivery days scored by that commit; REPLAY_RANGE any closed window inside its caches."""

import json

from est_harness import (
    CANDIDATE,
    assert_same_run,
    copied_tree,
    read_only_tree,
    run_cli,
    run_frozen,
    saved_forecast_paths,
)

NODE = "TH_SP15_GEN-APND"
ISSUE_SNAPSHOT = "wx_20260826T1655Z_2026-08-27.csv"
ISSUE_CLOCK = "2026-08-26T16:55:49.830028+00:00"
ISSUE_TARGET = "2026-08-27"
EVALUATE_CLOCK = "2026-08-28T00:51:00+00:00"
EVALUATE_DATES = ["2026-07-06", "2026-07-08", "2026-08-09", "2026-08-27"]
REPLAY_RANGE = ("2026-03-01", "2026-08-20")


def test_frozen_predict_reproduces_the_committed_issue(anchor_tree, tmp_path):
    tree = copied_tree(tmp_path / "issue", source=anchor_tree)
    snapshot = tree / "data" / "wx_snapshots" / ISSUE_SNAPSHOT
    run = run_frozen(CANDIDATE, "predict", ISSUE_CLOCK, snapshot, ["--out-dir", "issue"], tree)
    assert run.returncode == 0, run.stderr
    csv, png = saved_forecast_paths(run.stdout)
    assert csv == f"issue/dam_{NODE}_{ISSUE_TARGET}.csv"
    committed = anchor_tree / "forecasts" / f"dam_{NODE}_{ISSUE_TARGET}.csv"
    assert (tree / csv).read_bytes() == committed.read_bytes()
    assert (tree / png).read_bytes()[:8] == b"\x89PNG\r\n\x1a\n"


def test_frozen_evaluate_leaves_the_scorecard_and_reissues_unchanged(anchor_tree, tmp_path):
    tree = copied_tree(tmp_path / "score", source=anchor_tree)
    for day in EVALUATE_DATES:
        run = run_frozen(CANDIDATE, "evaluate", EVALUATE_CLOCK, None, ["--date", day], tree)
        assert run.returncode == 0, run.stderr
    for name in ("scorecard.csv", "reissues.csv"):
        assert (tree / "forecasts" / name).read_bytes() == (
            anchor_tree / "forecasts" / name
        ).read_bytes()


def test_backtest_reproduces_the_committed_routing(anchor_tree, tmp_path):
    tree = copied_tree(tmp_path / "backtest", source=anchor_tree)
    run = run_cli(CANDIDATE, ["backtest"], tree)
    assert run.returncode == 0, run.stderr
    written = json.loads((tree / "routing.json").read_text())
    committed = json.loads((anchor_tree / "routing.json").read_text())
    assert written["routing"] == committed["routing"]
    assert written["rule"] == committed["rule"]


def test_replay_over_a_closed_window_does_not_move_with_cache_growth(anchor_tree, tmp_path):
    start, end = REPLAY_RANGE
    argv = ["replay", "--start", start, "--end", end, "--k", "1"]
    anchored = copied_tree(tmp_path / "anchor", source=anchor_tree)
    current = read_only_tree(tmp_path / "current")
    on_anchor = run_cli(CANDIDATE, argv, anchored)
    on_current = run_cli(CANDIDATE, argv, current)
    assert_same_run(
        on_anchor, on_current, anchored, current, [f"forecasts/replay_k1_{start}_{end}.csv"]
    )
