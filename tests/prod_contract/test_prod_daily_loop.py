"""The daily loop's own logic with git and the forecaster stubbed: what `publish()` stages,
the issue window, the dead-man check and which saved forecasts are pending a score. Nothing
here runs git, the forecaster or the network: `_git`, `_estimator`, `_has_remote` and the
clock are replaced on the module, and `subprocess.run` (the staged-diff probe) too."""

from datetime import datetime
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

import daily_loop as dl

LA = ZoneInfo("America/Los_Angeles")


def _at(hhmm: tuple[int, int], day=(2026, 10, 2)) -> datetime:
    return datetime(*day, *hhmm, tzinfo=LA)


@pytest.fixture
def loop(monkeypatch, tmp_path):
    """The module with every side effect recorded instead of performed."""
    calls = []
    monkeypatch.setattr(dl, "FORECASTS", tmp_path)
    monkeypatch.setattr(dl, "_git", lambda *args: calls.append(("git", *args)))
    monkeypatch.setattr(dl, "_estimator", lambda *args: calls.append(("estimator", *args)))
    monkeypatch.setattr(dl, "_has_remote", lambda: True)
    monkeypatch.setattr(dl.subprocess, "run", lambda *a, **k: SimpleNamespace(returncode=0))
    monkeypatch.setattr(dl, "_now", lambda now=None: _at((8, 40)))
    return SimpleNamespace(calls=calls, forecasts=tmp_path)


def test_publish_stages_exactly_the_production_state(loop):
    dl.publish()
    assert loop.calls[0] == ("git", "add", "forecasts", "data", "models", "daily_loop.sh")
    assert loop.calls[-1] == ("git", "push", "-q")
    assert not any(c[1] == "commit" for c in loop.calls), "nothing staged, nothing committed"


def test_publish_commits_when_the_add_staged_something(loop, monkeypatch):
    monkeypatch.setattr(dl.subprocess, "run", lambda *a, **k: SimpleNamespace(returncode=1))
    dl.publish()
    kinds = [c[1] for c in loop.calls]
    assert kinds == ["add", "commit", "push"]
    assert loop.calls[1][2:4] == ("-q", "-m") and loop.calls[1][4].startswith(
        "Daily loop 2026-10-02 08:40"
    )


def test_publish_does_not_push_without_a_remote(loop, monkeypatch):
    monkeypatch.setattr(dl, "_has_remote", lambda: False)
    dl.publish()
    assert [c[1] for c in loop.calls] == ["add"]


@pytest.mark.parametrize("hhmm", [(5, 59), (9, 56), (23, 30)])
def test_issue_is_closed_outside_the_window(loop, monkeypatch, hhmm):
    monkeypatch.setattr(dl, "_now", lambda now=None: _at(hhmm))
    assert dl.issue() == "closed"
    assert loop.calls == []


def test_issue_skips_when_tomorrow_is_already_issued(loop):
    (loop.forecasts / f"dam_{dl.NODE}_2026-10-03.csv").write_text("x\n")
    assert dl.issue() == "exists"
    assert loop.calls == []


def test_issue_calls_predict_inside_the_window(loop):
    assert dl.issue() == "issued"
    assert loop.calls == [("estimator", "predict")]


def test_check_issued_raises_after_the_window_opens_without_a_forecast(loop, monkeypatch):
    with pytest.raises(RuntimeError, match="no forecast issued for 2026-10-03"):
        dl.check_issued()
    (loop.forecasts / f"dam_{dl.NODE}_2026-10-03.csv").write_text("x\n")
    dl.check_issued()
    (loop.forecasts / f"dam_{dl.NODE}_2026-10-03.csv").unlink()
    monkeypatch.setattr(dl, "_now", lambda now=None: _at((5, 59)))
    dl.check_issued()  # before the window opens nothing is due yet


def test_pending_score_dates_ignores_reissues_scored_days_and_the_future(loop):
    node = dl.NODE
    for name in (
        f"dam_{node}_2026-09-29.csv",
        f"dam_{node}_2026-09-30.csv",
        f"dam_{node}_2026-10-01.csv",
        f"dam_{node}_2026-10-02.csv",
        f"dam_{node}_2026-10-02.reissue-20261001T1700Z.csv",
        f"dam_{node}_2026-10-03.csv",
    ):
        (loop.forecasts / name).write_text("x\n")
    (loop.forecasts / "scorecard.csv").write_text(
        "date,node,model_gen,he_pt,p10,p50,p90,actual\n2026-09-30,x,y,1,1,1,1,1\n"
    )
    (loop.forecasts / "reissues.csv").write_text(
        "date,node,model_gen,he_pt,p10,p50,p90,actual\n2026-09-29,x,y,1,1,1,1,1\n"
    )
    assert dl.pending_score_dates() == ["2026-10-01", "2026-10-02"]


def test_score_runs_evaluate_for_the_day(loop):
    dl.score("2026-10-01")
    assert loop.calls == [("estimator", "evaluate", "--date", "2026-10-01")]
