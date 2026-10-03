"""Prefect isolation: the package guard in a subprocess whose HOME holds a profile shaped like a
logged-in one, the test session's own ephemeral profile, the two deployment-facing files that
must keep production's shape (prefect.yaml, the scheduled workflow), and the time budget the
scheduled job gives a hung source."""

import os
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from caiso_platform.paths import REPO_ROOT

PROBE = """
import os
import caiso_platform.orchestration.prefect_flows  # the guard runs on the package import
from prefect.settings import get_current_settings
s = get_current_settings()
print(os.environ.get("PREFECT_HOME", "-"))
print(str(s.home))
print(s.api.url or "-")
print("key-set" if s.api.key else "no-key")
"""
CLOUD_URL = "https://api.prefect.cloud/api/accounts/0/workspaces/0"
REFRESH_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "platform-refresh.yml"


def _logged_in_home(tmp_path) -> Path:
    home = tmp_path / "home"
    (home / ".prefect").mkdir(parents=True)
    (home / ".prefect" / "profiles.toml").write_text(
        'active = "cloud"\n\n[profiles.cloud]\n'
        f'PREFECT_API_URL = "{CLOUD_URL}"\nPREFECT_API_KEY = "pnu_not_a_real_key"\n'
    )
    return home


def _probe(home: Path, **extra: str) -> tuple[str, str, str, str]:
    """(PREFECT_HOME in the environment, settings.home, api url, key presence) as a bare
    interpreter sees them after importing the flows module."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("PREFECT_")}
    env["HOME"] = str(home)
    env.update(extra)
    out = subprocess.run(
        [sys.executable, "-c", PROBE],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    env_home, settings_home, url, key = out.stdout.splitlines()[-4:]
    return env_home, settings_home, url, key


def test_guard_redirects_a_bare_interpreter_away_from_a_logged_in_profile(tmp_path):
    home = _logged_in_home(tmp_path)
    env_home, settings_home, url, key = _probe(home)
    assert env_home != "-" and Path(env_home) != home / ".prefect"
    assert Path(settings_home) == Path(env_home)
    assert url == "-" and key == "no-key"


def test_guard_leaves_a_preset_prefect_home_alone(tmp_path):
    home = _logged_in_home(tmp_path)
    preset = tmp_path / "preset-home"
    preset.mkdir()
    env_home, settings_home, url, key = _probe(home, PREFECT_HOME=str(preset))
    assert Path(env_home) == preset and Path(settings_home) == preset
    assert url == "-" and key == "no-key"


def test_guard_does_nothing_when_an_api_url_is_given(tmp_path):
    home = _logged_in_home(tmp_path)
    env_home, settings_home, url, _ = _probe(home, PREFECT_API_URL="http://127.0.0.1:4200/api")
    assert env_home == "-" and Path(settings_home) == home / ".prefect"
    assert url == "http://127.0.0.1:4200/api"


def test_guard_can_be_switched_off_on_purpose(tmp_path):
    home = _logged_in_home(tmp_path)
    env_home, settings_home, url, key = _probe(home, CAISO_PLATFORM_USE_PREFECT_PROFILE="1")
    assert env_home == "-" and Path(settings_home) == home / ".prefect"
    assert url == CLOUD_URL and key == "key-set"


@pytest.mark.usefixtures("prefect_harness")
def test_the_test_session_runs_against_an_ephemeral_profile():
    from prefect.settings import get_current_settings

    assert "PREFECT_API_KEY" not in os.environ
    assert "prefect-home-" in os.environ["PREFECT_HOME"]
    settings = get_current_settings()
    assert settings.api.key is None
    assert Path(settings.home) == Path(os.environ["PREFECT_HOME"])
    assert "127.0.0.1" in (settings.api.url or "127.0.0.1")


def test_prefect_yaml_still_names_exactly_the_daily_deployment():
    body = yaml.safe_load((REPO_ROOT / "prefect.yaml").read_text())
    assert [d["name"] for d in body["deployments"]] == ["daily"]
    assert body["deployments"][0]["entrypoint"] == "flows.py:caiso_daily_loop"


def test_platform_refresh_workflow_is_read_only_scheduled_and_isolated():
    text = REFRESH_WORKFLOW.read_text()
    body = yaml.safe_load(text)
    assert body["permissions"] == {"contents": "read"}
    assert "contents: write" not in text
    assert body["concurrency"]["group"] == "platform-refresh"
    assert body["concurrency"]["cancel-in-progress"] is False
    triggers = body[True]  # YAML 1.1 reads the key `on` as a boolean
    assert triggers["schedule"] == [{"cron": "30 21 * * *"}]
    assert "workflow_dispatch" in triggers
    assert "PREFECT_API_URL" not in text and "PREFECT_API_KEY" not in text
    job = body["jobs"]["refresh"]
    assert job["timeout-minutes"] == 60
    commands = "\n".join(step.get("run", "") for step in job["steps"])
    assert 'make refresh ARGS="--docs --soft-ingest" PY=python' in commands
    assert "git add --dry-run forecasts data models daily_loop.sh" in commands
    assert "git push" not in commands and "git commit" not in commands


def test_the_job_budget_covers_one_hung_source_and_the_flows_carry_no_timeout():
    """The ingest timeout bounds a hung request only because the flows install no alarm of
    their own (the flow tests prove the interruption); the job's limit must then hold two
    attempts of it, the retry delay, and the install, audit, build and docs around them."""
    from caiso_platform.orchestration import prefect_flows

    assert prefect_flows.platform_refresh.timeout_seconds is None
    assert prefect_flows.platform_backfill.timeout_seconds is None
    ingest = prefect_flows.ingest_source
    assert (ingest.retries, ingest.retry_delay_seconds, ingest.timeout_seconds) == (1, 60, 1200)
    body = yaml.safe_load(REFRESH_WORKFLOW.read_text())
    job_seconds = body["jobs"]["refresh"]["timeout-minutes"] * 60
    hung_source = (ingest.retries + 1) * ingest.timeout_seconds + ingest.retry_delay_seconds
    assert hung_source + 15 * 60 <= job_seconds  # fifteen minutes for everything else
