#!/bin/bash
# Daily CAISO DAM loop: score published forecast days, then issue tomorrow's
# forecast inside the legal window (06:00-09:55 PT; bid deadline 10:00 PT).
# Scheduled by ~/Library/LaunchAgents/com.nic.caiso-daily.plist at 08:40 and
# 09:35 PT; launchd runs a missed slot at wake, and the window check below
# keeps a late wake from issuing post-deadline.
set -u
cd /Users/nic/Desktop/Caisopredictor || exit 1
PY=${PY:-.venv/bin/python}   # the GitHub workflow overrides with PY=python
NODE=TH_SP15_GEN-APND
LOG=daily_loop.log
[ -z "${CI:-}" ] && exec >>"$LOG" 2>&1   # on GitHub Actions, log to the console
echo "=== daily_loop $(date '+%F %T %Z') ==="

TODAY=$(date +%F)
# BSD (macOS) and GNU (Linux runner) date disagree on relative-date flags.
TOMORROW=$(date -v+1d +%F 2>/dev/null || date -d tomorrow +%F)

# With a remote configured, sync first so the local and cloud copies of the
# loop see each other's issues (offline is fine — carry on with local state).
if git remote get-url origin >/dev/null 2>&1; then
  git pull --rebase -q || echo "[loop] pull failed; continuing on local state"
fi

# Catch up scoring: any saved forecast for a delivery day <= today whose
# actuals have published but which is in neither scorecard nor reissues.
# evaluate is idempotent (re-runs replace the day's rows).
for f in forecasts/dam_${NODE}_????-??-??.csv; do
  [ -e "$f" ] || continue
  d=${f##*_}; d=${d%.csv}
  if [[ ! "$d" > "$TODAY" ]]; then
    if ! grep -q "^$d," forecasts/scorecard.csv 2>/dev/null &&
       ! grep -q "^$d," forecasts/reissues.csv 2>/dev/null; then
      $PY caiso_dam_estimator.py evaluate --date "$d" || echo "[loop] evaluate $d failed"
    fi
  fi
done

# Live issue for tomorrow, once per day, window-guarded. predict itself also
# refuses to overwrite an existing pre-deadline issue.
HHMM=$(date +%H%M)
FC=forecasts/dam_${NODE}_${TOMORROW}.csv
if [[ "$HHMM" > "0559" && "$HHMM" < "0956" ]]; then
  if [ ! -f "$FC" ]; then
    $PY caiso_dam_estimator.py predict || echo "[loop] predict FAILED for $TOMORROW"
  else
    echo "[loop] $FC already issued; skipping"
  fi
else
  echo "[loop] $HHMM PT outside issue window; scoring only"
fi

git add forecasts data models daily_loop.sh 2>/dev/null
git diff --cached --quiet || git commit -q -m "Daily loop $(date '+%F %H:%M %Z')"
if git remote get-url origin >/dev/null 2>&1; then
  git push -q || echo "[loop] push failed; will retry next run"
fi
echo "[loop] done"
