"""The Prefect flow end to end on the session's ephemeral API, with git, the forecaster and
the clock stubbed on `daily_loop`. The flow builds its tasks from `daily_loop`'s functions
at import, so the stubs replace what those functions call at run time (`_git`, `_estimator`,
`_has_remote`, `_now`, `FORECASTS`), never the functions themselves. Retries are zeroed where
a failure is expected: a retry costs real minutes."""

import os
from datetime import datetime
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

prefect = pytest.importorskip("prefect")

import daily_loop as dl  # noqa: E402
import flows  # noqa: E402

LA = ZoneInfo("America/Los_Angeles")
NOW = datetime(2026, 10, 2, 8, 40, tzinfo=LA)


@pytest.fixture
def stubbed(monkeypatch, tmp_path, prefect_harness):
    calls = []
    monkeypatch.setattr(dl, "FORECASTS", tmp_path)
    monkeypatch.setattr(dl, "_git", lambda *args: calls.append(("git", *args)))
    monkeypatch.setattr(dl, "_has_remote", lambda: True)
    monkeypatch.setattr(dl, "_now", lambda now=None: NOW)
    monkeypatch.setattr(dl.subprocess, "run", lambda *a, **k: SimpleNamespace(returncode=0))
    monkeypatch.setenv("CAISO_GIT_TOKEN", "x")  # skips the Secret block lookup
    (tmp_path / f"dam_{dl.NODE}_2026-10-01.csv").write_text("x\n")  # one day pending a score
    return SimpleNamespace(calls=calls, forecasts=tmp_path)


def test_flow_scores_issues_and_pushes(stubbed, monkeypatch):
    def estimator(*args):
        stubbed.calls.append(("estimator", *args))
        if args == ("predict",):
            (stubbed.forecasts / f"dam_{dl.NODE}_2026-10-03.csv").write_text("x\n")

    monkeypatch.setattr(dl, "_estimator", estimator)
    assert flows.caiso_daily_loop() == "issued"
    assert ("estimator", "evaluate", "--date", "2026-10-01") in stubbed.calls
    assert ("estimator", "predict") in stubbed.calls
    assert ("git", "push", "-q") in stubbed.calls
    assert stubbed.calls.index(("git", "push", "-q")) > stubbed.calls.index(
        ("estimator", "predict")
    )


def test_failed_predict_fails_the_flow_but_still_pushes(stubbed, monkeypatch):
    monkeypatch.setattr(flows.issue_forecast, "retries", 0)

    def boom(*args):
        if args == ("predict",):
            raise dl.subprocess.CalledProcessError(1, args)
        stubbed.calls.append(("estimator", *args))

    monkeypatch.setattr(dl, "_estimator", boom)
    state = flows.caiso_daily_loop(return_state=True)
    assert state.is_failed()
    assert ("git", "push", "-q") in stubbed.calls


def test_active_prefect_profile_is_not_a_cloud_profile(prefect_harness):
    from prefect.settings import get_current_settings

    settings = get_current_settings()
    assert settings.api.key is None
    assert os.environ.get("PREFECT_API_KEY") is None
    assert str(settings.home) == os.environ["PREFECT_HOME"]
    assert (
        settings.api.url is None
        or "127.0.0.1" in settings.api.url
        or "localhost" in settings.api.url
    )
