#!/usr/bin/env python3
"""Daily CAISO DAM loop: score published forecast days, then issue tomorrow's
forecast inside the legal window (06:00-09:55 PT; bid deadline 10:00 PT).

One implementation, three callers: the Prefect deployment (flows.py wraps
these steps as tasks - the on-time primary), GitHub Actions and launchd (both
via daily_loop.sh - backups). Every step is idempotent, so the callers can
overlap; each syncs with origin first and skips if another already issued.

Exits non-zero when the window has opened and tomorrow's forecast still does
not exist after the run, so a missed issue fails loudly instead of "succeeding".
"""
from __future__ import annotations

import os
import re
import subprocess
import sys
from datetime import date, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent
LA_TZ = ZoneInfo("America/Los_Angeles")
NODE = "TH_SP15_GEN-APND"
FORECASTS = ROOT / "forecasts"
WINDOW_OPEN, WINDOW_CLOSE = time(6, 0), time(9, 56)   # issue iff open <= now < close
# Used only where git has no configured identity (the Prefect runner).
BOT_IDENTITY = {"GIT_AUTHOR_NAME": "caiso-daily-bot", "GIT_AUTHOR_EMAIL": "nicdaal@stanford.edu",
                "GIT_COMMITTER_NAME": "caiso-daily-bot", "GIT_COMMITTER_EMAIL": "nicdaal@stanford.edu"}
# With CAISO_GIT_TOKEN set (Prefect runner), authenticate pull/push through a
# helper that reads the token from the environment - it never reaches argv or logs.
TOKEN_HELPER = "!f() { echo username=x-access-token; echo \"password=$CAISO_GIT_TOKEN\"; }; f"


def _now(now: datetime | None = None) -> datetime:
    return (now or datetime.now(tz=LA_TZ)).astimezone(LA_TZ)


def run(*cmd: str, env: dict | None = None) -> None:
    """Run a command from the repo root, echoing its output through print()
    (so Prefect's log_prints captures it); raise on a non-zero exit."""
    proc = subprocess.Popen(cmd, cwd=ROOT, env=env, text=True,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    for line in proc.stdout:
        print(line, end="", flush=True)
    if proc.wait():
        raise subprocess.CalledProcessError(proc.returncode, cmd)


def _git(*args: str) -> None:
    cmd, env = ["git"], dict(os.environ)
    if os.environ.get("CAISO_GIT_TOKEN"):
        cmd += ["-c", "credential.helper=", "-c", f"credential.helper={TOKEN_HELPER}"]
    if subprocess.run(["git", "config", "user.name"], cwd=ROOT, capture_output=True).returncode:
        env.update(BOT_IDENTITY)
    run(*cmd, *args, env=env)


def _has_remote() -> bool:
    return subprocess.run(["git", "remote", "get-url", "origin"], cwd=ROOT,
                          capture_output=True).returncode == 0


def _estimator(*args: str) -> None:
    run(sys.executable, "-u", "caiso_dam_estimator.py", *args)


def forecast_path(target: date) -> Path:
    return FORECASTS / f"dam_{NODE}_{target}.csv"


def sync() -> None:
    """Pull so this run sees issues made by the other schedulers."""
    if _has_remote():
        _git("pull", "--rebase", "-q")


def _recorded_dates(name: str) -> set[str]:
    path = FORECASTS / name
    if not path.exists():
        return set()
    return {line.split(",", 1)[0] for line in path.read_text().splitlines()}


def pending_score_dates(now: datetime | None = None) -> list[str]:
    """Saved forecasts for delivery days <= today that are in neither the
    scorecard nor the re-issue table (their actuals have published)."""
    today = _now(now).date().isoformat()
    done = _recorded_dates("scorecard.csv") | _recorded_dates("reissues.csv")
    pat = re.compile(rf"dam_{re.escape(NODE)}_(\d{{4}}-\d{{2}}-\d{{2}})\.csv")
    days = sorted(m.group(1) for f in FORECASTS.glob(f"dam_{NODE}_*.csv")
                  if (m := pat.fullmatch(f.name)))
    return [d for d in days if d <= today and d not in done]


def score(day: str) -> None:
    """Score one delivery day; evaluate is idempotent (re-runs replace its rows)."""
    _estimator("evaluate", "--date", day)


def issue(now: datetime | None = None) -> str:
    """Issue tomorrow's forecast once, inside the window. Returns 'issued',
    'exists' or 'closed'. predict itself also refuses to overwrite an existing
    pre-deadline issue."""
    now = _now(now)
    target = now.date() + timedelta(days=1)
    if not WINDOW_OPEN <= now.time() < WINDOW_CLOSE:
        print(f"[loop] {now:%H%M} PT outside issue window; scoring only")
        return "closed"
    if forecast_path(target).exists():
        print(f"[loop] {forecast_path(target).name} already issued; skipping")
        return "exists"
    _estimator("predict")
    return "issued"


def publish(now: datetime | None = None) -> None:
    """Commit and push whatever the run produced."""
    _git("add", "forecasts", "data", "models", "daily_loop.sh")
    if subprocess.run(["git", "diff", "--cached", "--quiet"], cwd=ROOT).returncode:
        _git("commit", "-q", "-m", f"Daily loop {_now(now):%Y-%m-%d %H:%M %Z}")
    if _has_remote():
        _git("push", "-q")


def check_issued(now: datetime | None = None) -> None:
    """Dead-man check: once the window has opened, tomorrow's forecast must exist."""
    now = _now(now)
    target = now.date() + timedelta(days=1)
    if now.time() >= WINDOW_OPEN and not forecast_path(target).exists():
        raise RuntimeError(f"no forecast issued for {target} (now {now:%H:%M} PT; "
                           "window 06:00-09:55 PT)")


def main() -> int:
    print(f"=== daily_loop {_now():%Y-%m-%d %H:%M:%S %Z} ===", flush=True)
    try:
        sync()
    except subprocess.CalledProcessError:
        print("[loop] pull failed; continuing on local state")
    for day in pending_score_dates():
        try:
            score(day)
        except subprocess.CalledProcessError:
            print(f"[loop] evaluate {day} failed")
    try:
        issue()
    except subprocess.CalledProcessError:
        print("[loop] predict FAILED")
    try:
        publish()
    except subprocess.CalledProcessError:
        print("[loop] commit/push failed; will retry next run")
    try:
        check_issued()
    except RuntimeError as e:
        print(f"[loop] MISSED ISSUE: {e}")
        return 1
    print("[loop] done")
    return 0


if __name__ == "__main__":
    sys.exit(main())
