#!/usr/bin/env bash
# Clean-export acceptance. Proves that a commit builds from a clean clone with one command, that
# the build is idempotent, and that nothing it generates can be staged by the production loop's
# `git add forecasts data models daily_loop.sh`.
#
#   PY=/path/to/dev/python bash scripts/acceptance.sh [ref]        # ref defaults to HEAD
#   ACCEPT_SKIP="simulate report" PY=... bash scripts/acceptance.sh  # skip named steps
#
# Steps, in order: lint, test, warehouse, simulate, report, then the clean-tree checks.
set -euo pipefail

REF=${1:-HEAD}
PY=${PY:?set PY to the dev interpreter, e.g. PY=.venv-dev/bin/python}
PY=$(cd "$(dirname "$PY")" && pwd)/$(basename "$PY")
SKIP=" ${ACCEPT_SKIP:-} "
SRC=$(git rev-parse --show-toplevel)
OUT=$(mktemp -d)
trap 'rm -rf "$OUT"' EXIT

step() { [[ "$SKIP" == *" $1 "* ]] && { echo "== skip: $1"; return 1; }; echo "== $1"; }

echo "== export $REF -> $OUT"
git -C "$SRC" archive "$REF" | tar -x -C "$OUT"
cd "$OUT"
git init -q
git add -A
git -c user.name=acceptance -c user.email=acceptance@localhost commit -q -m "export of $REF"

# Tests that replay the data of an older commit read it from a repository that has history.
export CAISO_HISTORY_REPO="$SRC"
# dbt deps is the only network step of a build; reuse an installed copy when there is one.
if [ -d "$SRC/warehouse/dbt_packages" ]; then cp -R "$SRC/warehouse/dbt_packages" warehouse/; fi

if step lint; then make lint PY="$PY"; fi
if step test; then make test-all PY="$PY"; fi
if step warehouse; then
    make warehouse PY="$PY"
    make dbt-parse PY="$PY"
    make test-warehouse PY="$PY"     # includes the morning-state build
    make warehouse PY="$PY"          # a second build must succeed on top of the first
fi
if step simulate; then make simulate ARGS="--type solar --mw 100 --site mojave" PY="$PY"; fi
if step report; then make report-check catalog-check PY="$PY"; fi

echo "== clean tree"
if [ -n "$(git status --porcelain)" ]; then
    echo "FAIL: the build left untracked or modified files:"; git status --short; exit 1
fi
if [ -n "$(git add --dry-run forecasts data models daily_loop.sh)" ]; then
    echo "FAIL: the production loop's publish() would stage generated files"; exit 1
fi

echo "ACCEPTANCE OK: $REF"
