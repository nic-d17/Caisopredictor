# Operations

The procedures that recur. Each is a short recipe; the mechanisms behind them are in
[`architecture.md`](architecture.md) (ingest, orchestration, testing) and
[`warehouse/README.md`](../warehouse/README.md) (the dbt project). `make` targets take
`PY=<interpreter>`; the Makefile gives every recipe a private `PREFECT_HOME` and no Prefect
Cloud API variables, so nothing here can reach the production deployment.

## Refresh and commit the platform's raw data

The fifteen-minute prices and the resource weather under `lake/raw/` are committed because
OASIS retains about 39 months and the clean-clone build is offline. The scheduled
`platform-refresh.yml` catches them up in the runner only; durability is a pull request, every
few weeks:

```bash
make ingest ARGS="run --sources fmm_lmp --mode refetch" PY=.venv-dev/bin/python   # from the data-driven start: provisional rows, the tail, 16 days
make ingest ARGS="run --sources resource_wx_solar resource_wx_wind resource_wx_sites" PY=.venv-dev/bin/python
make ingest ARGS="check" PY=.venv-dev/bin/python                                   # exit 1 on an error; warn: lines never fail
make warehouse PY=.venv-dev/bin/python                                             # the drift and completeness tests on the new files
git add lake/raw && git commit                                                     # then a pull request; CI builds twice
```

A refresh rewrites the current year's FMM file and moves `fetched_at_utc` on every row it
confirmed; `git diff --stat lake/raw` shows the vintage change. A run that ends `ok=False` with
`OASIS returned an error document` on a one-day chunk is an outage: nothing was written, no gap
was recorded, rerun it later. Never merge or push to `main` between 08:30 and 10:00 Pacific: the
forecast loop pulls once when it starts and pushes its commit minutes later from an ephemeral
runner without pulling again, so a push of ours in between makes its push non-fast-forward. The
run still ends green (it catches the failed push), its forecast is lost with the runner, and only
a later run inside the 06:00-09:55 window issues again.

`make clean` is not needed after a refresh: the ingest is an upsert on the interval key and the
incremental model's watermark is the fetch stamp, so the new rows are picked up by the next build.
It is needed after a branch switch or a revert of a raw-file commit (below).

## Add an evaluation window and republish

Published numbers quote the windows of `warehouse/seeds/evaluation_windows.csv` and nothing
else, so quoting newer data is a seed edit. Add a row (`window_id, basis, start_date, end_date,
description`) whose `end_date` is on or before the last complete day-ahead day and before the
newest issued forecast's target date; the singular test `forecast__windows_covered` refuses one
that is not, on both warehouse builds. Then:

```bash
make warehouse report catalog PY=.venv-dev/bin/python
git add warehouse/seeds/evaluation_windows.csv docs/results.json docs/results.md README.md warehouse/MODELS.md
```

`make report` rewrites `docs/results.json`, `docs/results.md` and the README results block;
`make report-check` (run by CI) recomputes every row and compares. A new row becomes a README
headline only when its id is added to `warehouse/seeds/headline_metrics.csv`, which a test holds
between 8 and 14 rows. A metric that is not yet published is a row of
`warehouse/seeds/metric_catalog.csv`; a measure named there that publishes nothing fails the
build (`reporting__catalog_rows_publish`).

## The cost of CI, and the alarm that shares it

`ci.yml` runs five jobs (lint, estimator, refactor-proof, platform, flyte) on every push to a
pull request and on code pushes to `main` (the loop's data commits are excluded by
`paths-ignore`). Estimated from the job list, that is about 30 Actions minutes per push to a pull
request and about 45 per push to `main`, which also runs the platform job on a second Python
version, and about five minutes a day for `platform-refresh.yml`; the Usage page of each run on
GitHub has the measured figure. `daily.yml`, the production loop's backup runner and its only
alarm, draws on the same monthly allowance of Actions minutes, and scheduled workflows stop
starting when it runs out, with no signal in the repository: a month that runs out of minutes
turns the alarm off.
Squash pushes to a pull request rather than pushing every commit; `cancel-in-progress` keeps a
burst of pushes from paying for superseded runs; if the allowance is tight, delete the
`schedule:` block of `platform-refresh.yml` before touching anything else.

## Run the refresh flow locally

```bash
make refresh ARGS="--no-ingest" PY=.venv-dev/bin/python                          # audit the thirteen sources, facts, dbt build, summary
make refresh ARGS="--sources fmm_lmp" PY=.venv-dev/bin/python                     # with the real OASIS refetch of the price tail
make backfill ARGS="--start 2026-01-01 --end 2026-02-01 --sources fmm_lmp --mode missing" PY=.venv-dev/bin/python
```

The flows go to an ephemeral local Prefect API: the Makefile exports a private `PREFECT_HOME`
under `lake/derived/` and unexports `PREFECT_API_URL` and `PREFECT_API_KEY`;
`caiso_platform/orchestration/__init__.py` does the same for a bare interpreter that has neither
variable set, so a logged-in `~/.prefect` profile is never picked up by accident. To run the
flows against a profile on purpose, set `CAISO_PLATFORM_USE_PREFECT_PROFILE=1`. The flow ends
`Failed` when the required source (`fmm_lmp`) or the dbt build fails and `Completed` with a
message naming every optional or external problem otherwise; the summary lands in
`lake/derived/exports/pnl_summary.md` and `ingest_summary.json`. One hung OASIS source costs at
most two attempts of the 1,200 s task timeout plus the 60 s retry delay.

## Rehearse an issue before changing the forecaster

Label a pull request `rehearse-issue` after 13:30 Pacific (so both runs see the same published
data and `evaluate` can score today), or dispatch `rehearse-issue.yml` with a `base_ref` and a
`candidate_ref`. The workflow installs `requirements.txt` only, copies `data/` and `forecasts/`
from the candidate twice, runs `predict` and `evaluate` with the base code on one copy and the
candidate on the other, and passes only when:

1. the six CAISO-backed caches of the two runs are byte-identical (the weather caches are
   compared and reported, not required: a model run can land between the two runs);
2. both logs carry the same `[predict] using <kind> bundle (N features)` line and no `WARNING`
   (a failed fetch is a warning and a stale cache, so a green run with a plausible forecast is
   exactly what a broken fetch path produces);
3. the base run's forecast file, the one its `[predict] saved` line names (after the morning
   issue a `.reissue-<stamp>Z.csv`), is reproduced byte for byte by the candidate run offline
   through the frozen-clock driver on the base run's caches and weather snapshot.

Offline self-check of the mechanics, no network: `python scripts/rehearse_issue.py --offline
--candidate . --work "$(mktemp -d)"`.

## Roll back a merge on `main`

```bash
git switch main
bash scripts/rollback_merge.sh <merge sha>
```

The script refuses to run from any other branch, then fetches `origin/main`, merges it (a merge,
never a rebase, so unrelated dirty files do not stop it), runs `git revert -m 1 --no-edit <sha>`
and pushes. The fetch and merge come first because the forecast loop pushes its own commits on
its scheduled morning runs, which makes a plain revert and push non-fast-forward. Run it outside
08:30 to 10:00 Pacific. A forecast that was already issued is not undone by a revert: the 09:20
run sees the file and skips, and the file stays in `forecasts/`.

## After the first intentional change to the forecaster

The refactor proof (`tests/refactor_proof/`, `make verify-split`, the `refactor-proof` CI job)
exists to accept one change, a pure move of the forecaster's code, and holds the orchestration
files and the forecaster byte-identical to a reference copy. Retire it once that move has issued
in production, or on the first intentional change to the forecaster (a new feature, a retrain)
if that comes first: delete `tests/refactor_proof/`, the `refactor-proof` job of `ci.yml` and the
`verify-split` target of the Makefile. On the intentional change, re-point the durable anchors
instead of loosening them: let the new code issue in production, set
`ANCHOR_COMMIT` in `tests/estimator/est_harness.py` to a commit holding that issue, and
`ISSUE_SNAPSHOT`, `ISSUE_CLOCK` (its `issued_at_utc`) and `ISSUE_TARGET` in
`tests/estimator/test_est_anchors.py` to that issue's snapshot name, clock and delivery date;
`EVALUATE_DATES` become days that commit scored and `REPLAY_RANGE` a closed window inside its
caches. `tests/prod_contract/csv_headers.json` is regenerated only when a raw file's header
changes on purpose. If `requirements.txt` is pinned before the proof is retired, regenerate
`tests/refactor_proof/protected.sha256` in the same commit, or the hash lock goes red.

## Deploying the platform flows to a Prefect worker

A deployment would be `prefect deploy
caiso_platform/orchestration/prefect_flows.py:platform_refresh --name refresh --pool <a process
or docker pool with this repository checked out and requirements-platform.txt installed> --cron
"30 21 * * *"` against the chosen profile (`CAISO_PLATFORM_USE_PREFECT_PROFILE=1`), with
`platform_backfill` registered the same way and run by hand with its dates. Not on the managed
pool: its container is ephemeral and starts from a fresh clone, so a refresh there writes
nothing durable (the warehouse and the exports die with the container, and the flows never
push), and its minutes are the same free-tier allowance the issue path draws on. The read-only
Actions job keeps the artifacts, cannot contend with the issue run and costs nothing new, which
is why the schedule lives there. `prefect.yaml` names exactly one deployment, the production
loop's, and a test keeps it that way.

## `make clean` and `--full-refresh`

`make clean` removes `warehouse/target`, `warehouse/logs`, the DuckDB file and `lake/derived`;
the next `make warehouse` rebuilds everything from the committed files. `make dbt ARGS="build
--select fct_fmm_prices_15min --full-refresh"` rebuilds the one incremental model alone. Either
is required after any change to `lake/raw/fmm_lmp/` that is not an upsert through `ingest run`
(a branch switch, a revert of a raw-file commit): a `delete+insert` model never deletes rows its
source lost, and the drift test `prices__fmm_15min_matches_files` turns that state into a red
build that names `make clean`.
