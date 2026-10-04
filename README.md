# CAISO SP15 day-ahead price forecaster and data platform

A day-ahead price forecaster for the CAISO SP15 trading hub, scheduled in production to issue a
P10/P50/P90 curve before the 10:00 PT bid deadline, and the data platform built around it: a
DuckDB warehouse that dbt builds from the committed files, three simulated books (virtual bids, a
battery, hypothetical solar and wind) settled in SQL into one ledger and one daily PnL table, a
renewable resource simulator, and Prefect and Flyte orchestration. Python 3.12 or 3.13 is required
for every command below; the pinned numpy and scipy have no wheels for 3.11 or older.

## Results

<!-- results:start -->
Headline rows of [`docs/results.md`](docs/results.md), each measured on a closed window with the settled days it covers; `make report` regenerates this block and `make report-check` verifies it against the warehouse.

| what | value | baseline | window | days |
|---|---|---|---|---|
| Capture of perfect foresight, bess_sp15_100mw_4h model_p50 | 0.939 | yesterday's prices (naive recent): 0.944 | oos_pristine | 43 |
| Capture of perfect foresight, bess_sp15_100mw_4h model_p50 | 0.959 | yesterday's prices (naive recent): 0.965 | live_2026q3 | 16 of 51 (2026-07-07 to 2026-08-26) |
| Flat premium, band_fade_k100 replay gross | -$109 |  | oos_all | 141 |
| Hour-shape term, band_fade_k100 replay gross | -$165 |  | oos_all | 141 |
| Selection, band_fade_k100 replay gross | $168 | a four-week price band (naive band fade): -$722 | oos_all | 141 |
| t-statistic of daily selection, band_fade_k100 replay gross | t = 0.33 | a four-week price band (naive band fade): t = -0.42 | oos_all | 141 |
| Selection, band_fade_k100 live gross | $731 | a four-week price band (naive band fade): -$1,279 | live_2026q3 | 16 of 51 (2026-07-07 to 2026-08-26) |
| t-statistic of daily selection, band_fade_k100 live gross | t = 1.59 | a four-week price band (naive band fade): t = -0.58 | live_2026q3 | 16 of 51 (2026-07-07 to 2026-08-26) |
| Shape value factor next to the fleet's, solar_mojave_100mw 2025 | 0.422 | fleet forecast's value factor: 0.405 | cy2025 | 365 |
| Realized price per potential MWh, solar_mojave_100mw curtail_negative 2025 | 16.71 $/MWh | flat day-ahead price: 32.22 $/MWh | cy2025 | 365 |
| Revenue per MW-year, solar_mojave_100mw curtail_negative 2025 | 49,094 $/MW-yr |  | cy2025 | 365 |
| MAE of the P50, live k1 | 6.10 $/MWh | same hour on the issue day (naive recent): 6.92 $/MWh | live_2026q3 | 16 of 51 (2026-07-07 to 2026-08-26) |
| P10-P90 band coverage, live k1 | 0.714 |  | live_2026q3 | 16 of 51 (2026-07-07 to 2026-08-26) |
| MAE of the P50, replay k1 | 4.21 $/MWh | same hour on the issue day (naive recent): 4.75 $/MWh | oos_pristine | 43 |

Platform: 55 models, 449 dbt data tests, 19 sources, 8 seeds; a clean clone builds in 56 s; data through day-ahead prices 2026-08-28 23:00 UTC, fifteen-minute prices 2026-10-03 01:15 UTC, live forecasts 2026-08-27, replay 2026-08-25 (data commit `7f101ec978c14565a6d636f21cfc91bc29e038cb`).
<!-- results:end -->

Every row above is a row of `marts.rpt_published_metrics`, measured on a closed evaluation window
from the `evaluation_windows` seed; the full table is [`docs/results.md`](docs/results.md). The
windows: `cy*` are calendar years of price history; `oos_*` are out-of-sample replay windows,
forecasts reconstructed from archived inputs through the forecaster's own CLI, of which
`oos_all` is every replay day and `oos_pristine` the part no model or layer decision has seen;
`live_2026q3` holds the forecasts production issued before the deadline for its delivery days,
which cover only some of them (the days column): the window predates the Prefect deployment
described under Scheduling (`git log -- prefect.yaml`), and the schedulers before it, a job on a
workstation and a late-starting Actions cron, missed the issue window on most mornings. A
position-day moves `pending -> provisional -> settled` as its prices are published and confirmed;
every day of a closed window is `settled`, and the platform refresh that advances a day is a
daily batch.

**Storage.** The battery book is where the forecast matters least: the forecast-driven schedule
(`model_p50`, the daily LP committed on the forecast P50) captures most of what perfect foresight
earns, but so does the same schedule run on yesterday's prices (the baseline column), and on both
rows yesterday's prices capture more. That holds on every replay window after the training date
and on the live window ([`docs/results.md`](docs/results.md)); the forecast's replay advantage is
confined to `oos_selection`, the window that selected the model, and to `oos_all`, which contains
it. Day-ahead-only arbitrage for a four-hour battery rides the daily price shape, which is stable;
the battery here commits a self-schedule on a point forecast, where a real resource bids
economically. The dollar scale of the book (net PnL per MW-day by window, and per kW-year on the
two full calendar years for the schedules that run on them: yesterday's prices, last week's and
the perfect-foresight ceiling) is on `docs/results.md`, where the ceiling falls from 2024 to 2025
as the mean daily spread between the four highest and the four lowest hours narrows.

**Trading.** The virtual-bid book is a mechanism demonstration on the replay and live days the
table shows, 1 MW paper positions at the hub before fees and uplift (`gross` in the labels is the
scenario without fees; `docs/results.md` adds net PnL under an assumed fee haircut). The rule: in
every hour whose P10, P50 and P90 are strictly increasing, 1 MW of virtual supply offered at the
forecast P90 and 1 MW of virtual demand bid at the P10; `k` scales both limits between the P50
and the band edges (`k100` is the full band, the book of record; `k050` and `k000` are
sensitivities), and the naive band is the empirical P10/P90 of the same hour over the trailing
four weeks. The headline is selection (gross PnL minus the unconditional day-ahead premium and
the hour-shape term) with its daily t-statistic, read against the same bid rule on the naive
band; the flat premium and hour-shape rows next to it are the two terms taken out, so the three
`oos_all` rows sum to gross PnL. Trading quotes `oos_all` for the larger sample, since the bid
rules were fixed before any real-time price was joined ([`docs/pnl.md`](docs/pnl.md)); on
`oos_pristine` selection reads the same way. Both t-statistics are below 2, as is
`oos_pristine`'s: the selection result is a null, which is what a day-ahead price forecast that
is not a spread forecast should give. Nothing is annualised or scaled by MW.

**Supply.** Hub-priced, day-ahead-settled simulated plants on full calendar years only. The shape
value factor belongs to the resource's shape (the same for both strategies) and sits next to the
SP15 fleet forecast's over the same hours, a check on the simulated shape. The realized price per
potential MWh, next to the flat day-ahead price, and the revenue are the book of record's,
`curtail_negative`, which delivers unless the day-ahead price is negative (`must_run`, which
delivers at any price, is on `docs/results.md`).

**Forecast skill.** The live rows rest on 16 forecasts, the ones production issued before the
deadline for delivery days 2026-07-07, 2026-07-08, 2026-07-13, 2026-08-09, 2026-08-10 and
2026-08-16 to 2026-08-26: a short record with long gaps. Only a day's first file counts, and
only if it is complete, time-stamped and issued the day before delivery, before the deadline;
the forecaster's own `forecasts/scorecard.csv` also scores files that do not, and nothing issued
for a day after the window's end is quoted. `k1` in the labels is that one-day-ahead forecast,
the one the books use. The P50 beats yesterday's price at horizon 1 on the live and the pristine
replay rows, but the live band is too narrow: fewer actual prices fall inside it than its
quantiles promise. On the horizon curve in `docs/results.md` the far bundle loses to yesterday's
price at every horizon from 2 to 7.

## Architecture

```mermaid
flowchart LR
  subgraph PROD["Issue path: unchanged, deadline 10:00 PT"]
    S["Prefect Cloud 08:40 / 09:20 PT; GitHub Actions backup"] --> L["daily_loop.py"]
    L --> E["caiso_dam_estimator.py evaluate / predict"]
  end
  E --> G[("data/ forecasts/ models/ : committed state, written only by the loop")]
  subgraph ING["Platform ingest: never pushes"]
    O["OASIS FMM prices"] --> W["write, audit, publish"]
    M["Open-Meteo DNI/DHI, HRRR 80 m wind"] --> W
  end
  W --> R[("lake/raw : committed, platform-owned")]
  subgraph PY["Python fact builders: decisions, no dollars"]
    F1["replay k=1..7 via the forecaster CLI"]
    F2["land forecasts with a UTC key"]
    F3["virtual bids"]
    F4["battery dispatch LP"]
    F5["solar / wind physics"]
  end
  G -. read only .-> PY
  R -. read only .-> PY
  PY --> D[("lake/derived : gitignored Parquet")]
  subgraph DBT["dbt on DuckDB: the business logic"]
    ST["staging"] --> IN["intermediate: clearing, legs, offer floor"] --> MA["marts: prices, skill, ledger, PnL, supply"]
  end
  G -. read_csv .-> ST
  R -. read_csv .-> ST
  D -. read_parquet .-> ST
  MA --> OUT["results report, step summary, dbt docs, simulate CLI"]
```

| thing | status |
|---|---|
| Prefect Cloud `caiso-daily-loop/daily` | live, unchanged; the only deployment `prefect.yaml` names |
| GitHub Actions `daily.yml` | live, unchanged: backup and alarm |
| `ci.yml` | pull requests, manual dispatch and code pushes to `main`; read-only |
| `platform-refresh.yml` | daily at 21:30 UTC and on dispatch; read-only; catches FMM up in the runner only and publishes a PnL summary |
| `rehearse-issue.yml` | on the `rehearse-issue` label of a pull request, or dispatched with a base and a candidate ref; read-only |
| Prefect deployments for the platform flows | none, and no deployment file; `docs/operations.md` says how one would be registered and why not on the managed pool |
| Committing refreshed FMM or resource weather | by hand, through a pull request, every few weeks |
| Flyte launch plan | serialised by `pyflyte package` in CI; never registered |

Three rules hold the two halves apart. The orchestration of the issue path is byte-identical to
the versions `tests/refactor_proof/protected.sha256` records: `flows.py`, `daily_loop.py`,
`daily_loop.sh`, `prefect.yaml`, `requirements.txt` and `daily.yml` are hash-locked by a test,
and the forecaster they call is `caiso_dam_estimator.py`. Python decides, SQL keeps the books:
Python emits bids, dispatch and potential generation as facts; clearing, curtailment,
settlement, PnL and attribution are dbt models, and Python's only dollar figure is a control
total a dbt test reconciles against. One writer per store: production writes `data/`,
`forecasts/` and `models/`; platform ingest writes `lake/raw/`; the fact builders write
`lake/derived/`; dbt alone writes the DuckDB file. [`docs/architecture.md`](docs/architecture.md)
has the lineage, the daily timeline and the test tiers.

## Reproduce

```bash
python3 -m venv .venv-dev && .venv-dev/bin/pip install -r requirements-dev.txt -c constraints.txt
make warehouse PY=.venv-dev/bin/python        # fact builders, then dbt build, tests included
make report-check PY=.venv-dev/bin/python     # recompute every published number and compare
```

The build reads only committed files; its wall time is the figure in the results block. The only
steps that touch the network are `pip install` and `dbt deps` (run once, when
`warehouse/dbt_packages/` is missing). `make report` regenerates `docs/results.json`,
`docs/results.md` and the results block above; `make catalog` regenerates
[`warehouse/MODELS.md`](warehouse/MODELS.md). `make docs` writes the dbt documentation site to
`warehouse/target/static_index.html`, and `.venv-dev/bin/python -m caiso_platform dbt -- show
--inline "select ..."` queries the built warehouse.

## Data model

Hourly facts are keyed and joined on `ts_utc`, the UTC interval start. A Pacific operating day
carries three hour labels from `dim_hour`: `hour_seq` (the ordinal hour, 1 to 23, 24 or 25, with
`opr_date` the only local-time key), `he_pt` (the forecaster's hour ending, a label that repeats
on the fall-back day) and `he_caiso` (OASIS `OPR_HR`, where the repeated hour is 25). No expression
depends on the session time zone: every view is queried under a UTC and a Pacific session by a
test. Signs follow the book: positive energy is sold to the market and `amount_usd = energy_mwh *
price_usd_mwh` on every ledger line, so PnL is a plain sum. Every source is a file in the
repository read at build time (no loader, no state to drift), and every published number quotes
a closed window of the `evaluation_windows` seed.

```mermaid
flowchart LR
  s1["stg_caiso__*"] --> da["fct_dam_prices_hourly"]
  s2["stg_caiso_rt__fmm_lmp"] --> rh["int_prices__fmm_hourly"]
  da --> ph["fct_prices_hourly"]
  rh --> ph
  s3["stg_forecaster__*"] --> fh["fct_forecast_hourly"] --> fe["fct_forecast_error_hourly"] --> sk["rpt_forecast_skill"]
  da --> fe
  s4["stg_positions__virtual_bids"] --> cb["int_trading__cleared_bids"] --> lt["int_ledger__trading"]
  ph --> cb
  s5["stg_positions__battery_dispatch"] --> ls["int_ledger__storage"]
  s6["stg_resources__generation"] --> dl["int_supply__delivered_hourly"] --> lu["int_ledger__supply"]
  da --> ls
  da --> dl
  lt --> led["fct_settlement_hourly"]
  ls --> led
  lu --> led
  led --> pd["fct_pnl_daily"] --> rp["rpt_* summaries"] --> hm["rpt_published_metrics"]
  sk --> hm
```

Five models worth reading: [`dim_hour`](warehouse/models/marts/core/dim_hour.sql) (the three hour
labels and both DST days), [`fct_prices_hourly`](warehouse/models/marts/prices/fct_prices_hourly.sql)
(day-ahead next to the fifteen-minute mean, with the price status),
[`int_trading__cleared_bids`](warehouse/models/intermediate/pnl/int_trading__cleared_bids.sql)
(the clearing rule and the tie), [`fct_settlement_hourly`](warehouse/models/marts/pnl/fct_settlement_hourly.sql)
(one ledger contract for three books) and
[`rpt_trading_strategy_summary`](warehouse/models/marts/pnl/rpt_trading_strategy_summary.sql)
(the attribution). The one incremental model is `fct_fmm_prices_15min`: real-time prices arrive
provisional and are confirmed or corrected by later fetches, and a backfill lands older tranches
after newer ones, so its watermark is the fetch stamp (load time), not the interval date; a drift
test keeps the table equal to the files on every build. Every model with its grain, key and test
count: [`warehouse/MODELS.md`](warehouse/MODELS.md); the dbt project's conventions:
[`warehouse/README.md`](warehouse/README.md).

## Revenue analytics

Three simulated books, side by side and never summed: `trading` (1 MW convergence bids at the
hub), `storage` (a 100 MW / 400 MWh battery on the daily LP of `battery_sim.py`) and `supply`
(four hypothetical 100 MW plants). Settlement: a virtual award is paid the day-ahead price and
liquidated at the simple mean of the four fifteen-minute prices of the hour; a bid clears on a
strict inequality, so a tie does not clear; the battery's committed schedule is a day-ahead
schedule delivered exactly, with separate charge, discharge and non-cash degradation lines; a
plant delivers unless the price is below its offer floor; an hour without all four real-time
intervals is null, never zero. A position exists before its prices do: committed before
the deadline, `pending` until every position hour has its prices, `provisional` while a real-time
price is inside its correction window, `settled` after. Every summary carries its day set, its
window and its baselines (the same schedule on yesterday's prices; the same bid rule on a naive
band; the unconditional premium of a price taker). [`docs/pnl.md`](docs/pnl.md).

## Supply analytics

A resource is a row of `warehouse/seeds/supply_resources.csv` at a site of the `weather_sites`
seed: add one, run `make warehouse`, read `marts.rpt_supply_resource_yearly`. A site whose
weather is not yet under `lake/raw/resource_weather/` needs it fetched first, by the weather
ingest of [`docs/operations.md`](docs/operations.md), which requests every site a resource row
names; `simulate --lat ... --lon ... --name ... --weather fetch` runs a one-off point without a
seed row. The same code and SQL behind one command:

```bash
.venv-dev/bin/python -m caiso_platform simulate --type solar --mw 100 --site mojave
```

It simulates the plant from the committed weather (DNI/DHI and HRRR 80 m wind, SP15 sites),
builds the supply reports into its own DuckDB file, and prints one row per strategy and calendar
year (capacity factor, flat and capture price, the shape value factor and its realized form,
curtailed and negative-price shares, revenue and revenue per MW-year, partial years flagged) plus
the shape-validation row per full year (correlations and value factor next to the SP15 fleet
forecast's). The supply headlines in the results block are Mojave's 2025 rows of the two models
this command builds ad hoc and `make warehouse` builds for `make report` to publish: the shape
value factor from `rpt_supply_shape_validation`, and the realized price and revenue from the
`curtail_negative` row of `rpt_supply_resource_yearly`, where the realized price per potential
MWh is `realized_price_usd_per_potential_mwh`, the realized value factor times the flat price in
the printout. [`docs/simulator.md`](docs/simulator.md).

## Ingest and orchestration

`caiso_platform/ingest/registry.py` lists every source once: four platform-owned (fifteen-minute
prices from OASIS, solar and wind weather from Open-Meteo, the weather sites), written by one
audited path, and nine external, the caches the forecast loop writes on the issue path, which the
platform checks and never writes. `ingest run --mode missing` fetches only the chunks that are not
complete, so a second run makes zero requests and an interior hole is repaired; `--mode refetch`
re-requests a window and upserts, which is how provisional prices become final. Each chunk is
fetched into a staged copy, audited and published atomically, so a failed run leaves the previous
chunk's files in place. The platform flow (`make refresh ARGS="..."`, `make backfill ARGS="..."`)
ingests, checks all thirteen sources, builds the facts and the warehouse and publishes a summary;
a scheduled read-only Actions job runs it daily. Durability comes from a by-hand pull request
every few weeks: `make ingest ARGS="run --sources fmm_lmp --mode refetch"` (a `missing` run skips
every chunk whose days are all present, final or not, so the last refresh's provisional prices
can stay provisional), the weather sources, `make ingest ARGS="check"`, then a commit of
`lake/raw/`, as [`docs/operations.md`](docs/operations.md) lays out. The Flyte workflows run by
local execution (`pyflyte run`, and the `flyte` CI job). They have never been registered to a
cluster.

## Engineering

| tier | where | what it proves |
|---|---|---|
| platform unit (`make test`) | `tests/platform` | pure functions on synthetic inputs: ingest, landing, bids, dispatch, physics, flows with fake fetchers |
| dbt (`make warehouse`) | `warehouse/` | keys, contracts, reconciliations, DST completeness, unit tests on hand-made rows |
| warehouse (`make test-warehouse`) | `tests/warehouse` | two builds per session (committed files, morning state), Python-versus-SQL parity for every book, the report round trip |
| forecaster, durable (`make test-estimator`, which also runs the contract tier) | `tests/estimator` | parsers, fetch paths, the production anchors that reproduce a committed issue byte for byte |
| production contract (`make safety`) | `tests/prod_contract` | the production-safety checklist as code |
| refactor proof (`make verify-split`) | `tests/refactor_proof` | the frozen reference copy of the forecaster and the differential suite, which accept only a pure move of its code; retired once such a move has issued, or at the first intentional change to the forecaster |

CI (`ci.yml`) runs the lint, estimator, refactor-proof, platform and Flyte jobs on every pull
request push, an estimated half hour of Actions minutes each time and more on a push to `main`;
the daily backup-and-alarm workflow draws on the same monthly allowance, so a month that runs out
of minutes turns the alarm off with no signal in the repository
([`docs/operations.md`](docs/operations.md)). Hygiene choices: no installable package (the
platform package is a plain directory at the root; Prefect reads a `pyproject.toml` from its
working directory), no type checker, no SQL linter, no pre-commit; `requirements.txt` is
unpinned; the exact versions the models were validated with are in `constraints.txt`. The
reasons: [`docs/decisions.md`](docs/decisions.md).

<!-- forecaster-package:start -->
The forecaster is the package [`caiso_dam/`](caiso_dam/), one module per concern, behind the
unchanged entry point `caiso_dam_estimator.py`. The move is proven by `make verify-split` (every
function body, constant and global binding identical to a frozen copy of the original script;
differential runs byte for byte) and by the production anchors of `make test-estimator`; module
map and rules for changing the code: [`docs/forecaster_package.md`](docs/forecaster_package.md).
<!-- forecaster-package:end -->

## Limitations

Positions are simulated paper positions, price-taker, 1 MW for virtuals; no fees, grid management
charges, uplift or collateral beyond the haircut scenarios, and the flexible-ramp term on virtuals
is not modelled. One hub price for everything, no nodal basis. Physical assets are assumed to
deliver their day-ahead schedule: no real-time deviations, ancillary services, resource adequacy or
capacity revenue; the battery resets its state of charge daily, commits a self-schedule on a point
forecast, and can charge and discharge in the same hour at deeply negative prices. Real-time
prices are re-fetched until final and flagged provisional until then; day-ahead prices are a first
fetch the legacy cache never revises. Samples are small (`oos_all`, of which `oos_selection`
chose the model; `live_2026q3`, with gaps; day counts in the results block), with a market
redesign on 2026-05-01 and a change of load and renewable forecast vintage on 2026-07-06 inside
them: no annualising of forecast-driven windows, no scaling by MW. Replay is a reconstruction
from archived inputs whose publication times are assumed. The platform refresh is a daily batch.
The forecaster's nine input caches are written by the forecast loop and cannot be repaired or
re-fetched by the platform. There is no energy-sales book: the repository has no customer load.
Plant physics are simplified, one weather grid point per plant, curtailment with perfect
foresight; the "history" weather cache is the archive's best-match model, not ERA5.
[`docs/limitations.md`](docs/limitations.md).

## Scheduling

The daily loop (`daily_loop.py`) scores published forecast days, then issues tomorrow's forecast inside the 06:00-09:55 PT window. It exits non-zero if the window has opened and no forecast exists afterwards.

- Primary: a Prefect Cloud deployment (`flows.py`, `prefect.yaml`) on a managed work pool, at 08:40 and 09:20 PT. The second run skips if the first issued.
- Backup: GitHub Actions (`.github/workflows/daily.yml`). Its cron starts late, so it mostly scores and acts as the alarm: the run fails when the day's issue was missed.

One-time Prefect setup, from the repo root:

```bash
pip install prefect
prefect cloud login
prefect work-pool create caiso-managed --type prefect:managed
# fine-grained GitHub token for this repo with Contents read/write
python -c "from prefect.blocks.system import Secret; import getpass; Secret(value=getpass.getpass('token: ')).save('caiso-github-token')"
prefect --no-prompt deploy --all
```

Re-run the last command after changing `prefect.yaml`. Flow code is cloned from `main` on every run, so code changes only need a push. `prefect deployment run caiso-daily-loop/daily` starts a run by hand.

## Repository map

- `caiso_dam_estimator.py` - the forecaster: gradient-boosted quantile models (P10, P50, P90) on weather, calendar, recent-price, gas and GHG, CAISO load and renewable forecast and outage features (a near bundle for one day ahead, a far bundle for two to seven), shifted hour by hour by their trailing errors, which also size the band; subcommands fetch, train, predict, evaluate, replay, backtest, compare and selftest (offline, on synthetic data: the one to run first)
- `daily_loop.py`, `daily_loop.sh`, `flows.py`, `prefect.yaml` - the production loop and its Prefect flow
- `battery_sim.py`, `exp_bundle_value.py` - the battery LP the storage book reuses, and a bundle experiment
- `data/`, `models/`, `forecasts/` - production state: caches, model bundles, issued forecasts and scores
- `caiso_platform/` - the platform: `ingest/`, `facts/`, `sim/`, `orchestration/`, `report.py`, `catalog.py`
- `warehouse/` - the dbt project; `lake/raw/` committed platform data, `lake/derived/` gitignored facts
- `tests/` - `platform/`, `warehouse/`, `estimator/`, `prod_contract/`, `refactor_proof/`
- `scripts/` - `acceptance.sh` (the clean-export check), `rehearse_issue.py`, `rollback_merge.sh`
- `docs/` - `architecture.md`, `pnl.md`, `simulator.md`, `operations.md`, `limitations.md`, `decisions.md`, the generated `results.md`; `docs/archive/` holds superseded pages with dated banners
- `dashboard/` - a static HTML snapshot built from the committed CSVs by `python3 dashboard/build_data.py`; it predates the warehouse and does not yet read it

Data sources: CAISO OASIS (day-ahead and fifteen-minute prices, fuel and GHG indices, load and
renewable forecasts) and CAISO's daily outage report; weather data by
[Open-Meteo.com](https://open-meteo.com/), licensed CC BY 4.0. Provenance of the committed
platform data: [`lake/raw/README.md`](lake/raw/README.md).
