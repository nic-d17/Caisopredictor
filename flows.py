"""Prefect deployment of the daily loop: the on-time primary scheduler.

The steps are daily_loop.py's, wrapped as tasks for retries and per-step
visibility. Deployed from prefect.yaml to a Prefect Managed work pool on an
America/Los_Angeles cron, so the issue lands inside the 06:00-09:55 PT window
year-round. A run that ends without tomorrow's forecast fails, which is what
the Prefect automation alerts on.

    prefect deploy --all          # (re)register the deployment
    python flows.py               # one local run against the current checkout
"""
from __future__ import annotations

import os

from prefect import flow, task
from prefect.blocks.system import Secret

import daily_loop as dl

GIT_TOKEN_BLOCK = "caiso-github-token"   # fine-grained PAT, contents:write on this repo

sync_repo = task(dl.sync, name="sync-repo", retries=2, retry_delay_seconds=20)
score_day = task(dl.score, name="score-day", retries=1, retry_delay_seconds=60)
# OASIS and Open-Meteo hiccups are the usual predict failure; three spaced
# retries still finish well inside the window from an 08:40 start.
issue_forecast = task(dl.issue, name="issue-forecast", retries=3, retry_delay_seconds=180)
publish = task(dl.publish, name="publish", retries=2, retry_delay_seconds=30)
check_issued = task(dl.check_issued, name="check-issued")


@flow(name="caiso-daily-loop", log_prints=True, timeout_seconds=1800)
def caiso_daily_loop() -> str:
    if "CAISO_GIT_TOKEN" not in os.environ:
        try:
            os.environ["CAISO_GIT_TOKEN"] = Secret.load(GIT_TOKEN_BLOCK).get()
        except ValueError:
            print(f"[flow] no '{GIT_TOKEN_BLOCK}' secret block; using ambient git credentials")

    sync_repo(return_state=True)   # a failed pull is survivable; a failed push is not
    for day in dl.pending_score_dates():
        score_day.with_options(task_run_name=f"score-{day}")(day, return_state=True)
    issued = issue_forecast(return_state=True)
    publish()                      # scoring results ship even when the issue failed
    outcome = issued.result()      # re-raises a predict failure
    check_issued()
    return outcome


if __name__ == "__main__":
    caiso_daily_loop()
