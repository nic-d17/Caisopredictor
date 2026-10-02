#!/bin/bash
# Backup entry point for the daily CAISO DAM loop (the logic lives in
# daily_loop.py; the on-time primary is the Prefect deployment in flows.py).
# Run by GitHub Actions (.github/workflows/daily.yml) and by
# ~/Library/LaunchAgents/com.nic.caiso-daily.plist; exits non-zero when
# tomorrow's forecast was not issued, so a missed day fails the run.
set -u
cd "$(dirname "$0")" || exit 1
PY=${PY:-.venv/bin/python}   # the GitHub workflow overrides with PY=python
[ -z "${CI:-}" ] && exec >>daily_loop.log 2>&1   # on GitHub Actions, log to the console
exec "$PY" -u daily_loop.py
