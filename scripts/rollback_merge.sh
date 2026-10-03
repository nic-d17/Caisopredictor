#!/usr/bin/env bash
# Revert one merge commit on main and push the revert, taking in first whatever the forecast
# loop has pushed since (its 08:40 run commits scores and caches, which makes a plain revert
# and push non-fast-forward).
#
#   bash scripts/rollback_merge.sh <merge sha>
#
# Runs only on a checkout of main: from any other branch the final push would publish that
# branch's history as main. The steps, each printed before it runs: fetch origin main; merge
# origin/main into main (a merge, never a rebase, so unrelated dirty files in the checkout do
# not stop it); git revert -m 1 --no-edit <sha>; push HEAD to main. The first failing step
# ends the script with its exit code.
set -euo pipefail

SHA=${1:?usage: rollback_merge.sh <merge sha>}
BRANCH=$(git rev-parse --abbrev-ref HEAD)
if [ "$BRANCH" != "main" ]; then
    echo "rollback_merge.sh: refusing to run from '$BRANCH'; check out main first" >&2
    exit 2
fi
git cat-file -e "${SHA}^{commit}" || { echo "rollback_merge.sh: unknown commit $SHA" >&2; exit 2; }

step() { echo "== $*"; "$@"; }
step git fetch origin main
step git merge --no-edit origin/main
step git revert -m 1 --no-edit "$SHA"
step git push origin HEAD:main
echo "== reverted $SHA on main"
