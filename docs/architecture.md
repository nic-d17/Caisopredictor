# Architecture

The repository holds a day-ahead price forecaster scheduled in production to issue before the
10:00 PT bid deadline, and the data platform around it: a DuckDB warehouse built by dbt from
committed files, fact builders in Python, simulated books settled in SQL, and the reports whose
numbers the README quotes. This page is the system and the data model; `warehouse/README.md` is
the operating manual of the dbt project, [`pnl.md`](pnl.md) the books,
[`simulator.md`](simulator.md) the plants, [`operations.md`](operations.md) the recurring
procedures.

## The system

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

Two pipelines share files and nothing else. The issue path (the production loop, the forecaster
it runs as a subprocess, and their orchestration files) is byte-identical to a reference and
hash-locked by a test; the platform reads what the loop commits and writes nowhere the loop
stages. Python decides and SQL keeps the books: the fact builders emit bids, dispatch and
potential generation as typed Parquet, and clearing, curtailment, settlement, PnL and
attribution are dbt models; Python's one dollar figure is a control total a dbt test reconciles
against. One writer per store:

| store | writer | reader |
|---|---|---|
| `data/`, `forecasts/`, `models/` (committed) | the production loop (`predict`, `evaluate`); `publish()` stages exactly these plus `daily_loop.sh` | file-backed dbt sources; the fact builders, read-only |
| `lake/raw/` (committed) | `python -m caiso_platform ingest run`, through one write-audit-publish path | file-backed dbt sources |
| `lake/derived/` (gitignored) | the fact builders, through `caiso_platform.io.write_parquet` against the registered schemas; the orchestrators' exports | derived dbt sources; `report`, `catalog` |
| `warehouse/caiso.duckdb` (gitignored) | dbt, as a subprocess with cwd `warehouse/` | `report`, `catalog`, the tests, a reader with a read-only connection |

After any platform command `git add --dry-run forecasts data models daily_loop.sh` prints
nothing, which is the test form of the second rule.

## Data model

### Sources

Everything the warehouse reads is a file in the repository. There is no loader and no state
between the files and the models: a build reads the files as they are, so the warehouse cannot
drift from them.

| source | files | written by | key | route into the warehouse |
|---|---|---|---|---|
| `caiso` | `data/lmp_<node>.csv`, `load_fc_2da.csv`, `ren_fc_dam_SP15.csv`, `gas_socal_citygate.csv`, `ghg_allowance.csv`, `outages_daily.csv` | the production forecast loop (`predict`, `evaluate`) | `ts_utc` (an instant; the outage file carries a report date, the GHG file a Pacific midnight) | file-backed dbt source: `read_csv(..., types={...})` at build time |
| `open_meteo` | `data/weather_prevrun.csv` | the production forecast loop | `ts_utc`, 385 value columns `<variable>_previous_day<N>__<site>` | file-backed source, unpivoted once into a staging table |
| `forecaster` | `forecasts/dam_<node>_<date>[.reissue-<stamp>Z].csv`, `scorecard.csv`, `reissues.csv`, and the replay this build runs | the forecast loop; the replay by `python -m caiso_platform facts replay` | Pacific date and `he_pt`, no UTC stamp | landed to `lake/derived/forecasts/*.parquet` with a UTC key by `caiso_platform.facts.forecasts`, then read as a source |
| `caiso_rt` | `lake/raw/fmm_lmp/<node>/<year>.csv` | `python -m caiso_platform ingest run` | `ts_utc` (fifteen-minute interval start) | file-backed source |
| `resource_weather` | `lake/raw/resource_weather/*.csv` | `ingest run` | `valid_time_utc`, `site` | file-backed source |
| `positions`, `resources` | `lake/derived/positions/*.parquet`, `lake/derived/resources/*.parquet` | the fact builders (`facts bids`, `dispatch`, `generation`) | per table, in `caiso_platform/schemas.py` | derived Parquet, read as sources |

Two directories, two writers: production writes `data/`, `forecasts/` and `models/` and nothing
else; the platform writes `lake/raw/` (committed, through one audited ingest path) and
`lake/derived/` (gitignored, rebuilt by `make warehouse`). dbt is the only process that writes
the DuckDB file. Every Parquet file under `lake/derived/` goes through
`caiso_platform.io.write_parquet`, which casts to the column list registered in
`caiso_platform/schemas.py` and refuses a frame that does not match it, so a producer cannot
drift from the staging model that reads its file.

Not modelled, on purpose: the committed `forecasts/replay_*.csv` (written before the
walk-forward layer existed; the build runs its own replay), `weather_history.csv` (the
forecaster's hindsight weather: the Open-Meteo archive's best-match model, labelled ERA5 in the
forecaster; the production model never sees it), `weather_histfcst.csv`, the live weather
snapshots under `data/wx_snapshots/`, the `.pre-mcc.bak` copy of the price cache, and the PNGs.

### Layers

| schema | materialisation | what lives there |
|---|---|---|
| `seeds` | tables from `warehouse/seeds/*.csv` | configuration as data: the eleven weather sites and their load weights, the closed evaluation windows, the strategies, the battery asset, the supply resources, the fee scenarios. Python reads the same files through `caiso_platform.seeds`. |
| `staging` | views (one table: the weather) | one model per source table: rename, cast, units, no joins. `stg_caiso__*`, `stg_open_meteo__weather_prevrun`, `stg_forecaster__*`, `stg_caiso_rt__*`, `stg_positions__*`, `stg_resources__*`. |
| `intermediate` | views | business rules that more than one mart needs: which issued forecasts are live, the persistence baselines, the hourly real-time price, clearing, the per-book ledgers. |
| `marts` | tables | what people query: the hour and date dimensions, prices (hourly and daily), fundamentals, weather by lead, the forecast family (hourly, error, daily error, skill by window), the settlement ledger and daily PnL, the supply and reporting tables. Every mart carries a description, a grain and a key test. |

Naming: `stg_<source>__<entity>`, `int_<area>__<what>`, `dim_`, `fct_`, `rpt_`; prices
`*_usd_mwh`, power `*_mw`, energy `*_mwh`. The error of a forecast is `p50 - actual`, the sign
the forecaster prints as bias.

### Lineage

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

`int_prices__fmm_hourly` reads the incremental `fct_fmm_prices_15min`, so the fifteen-minute
price store has a consumer whose numbers its watermark can move; `fct_dam_prices_hourly` is
built from the production cache alone, so everything day-ahead-settled stands without the
real-time ingest. Every model with its grain, key, materialisation and test count is in
`warehouse/MODELS.md`, regenerated by `make catalog`.

### Core marts

- `dim_hour` (one row per UTC hour, 2023-2027) and `dim_date` (one row per Pacific operating
  date, with `hours_in_day` and `bid_deadline_utc`): the only place Pacific calendar attributes
  are derived.
- `dim_window_day`: the `evaluation_windows` seed exploded over `dim_date`, the one place that
  decides which days a window covers.
- `fct_dam_prices_hourly` (node, UTC hour): the day-ahead price with its calendar labels; built
  from the production cache alone so that nothing day-ahead depends on the real-time ingest.
  `fct_dam_prices_daily` adds the daily level, range, negative hours and the TB4 spread.
- `fct_market_fundamentals_hourly` (UTC hour): the published fundamentals of every priced hour.
  Load is CAISO-wide, solar and wind are SP15 and their net load mixes the two scopes, as the
  forecaster's feature of that name does. Gas, GHG and the outage report are those of the
  operating date itself; the forecaster sees the previous day's.
- `dim_weather_site` and `fct_weather_forecast_hourly` (UTC hour, site, lead 1..7): the
  forecast-vintage weather, with `is_k1_issue_vintage` marking the rows a one-day-ahead issue
  sees. The load-weighted temperature of that vintage is the one column the fundamentals mart
  takes from it, so the weather sits in the lineage of a consumer.

## Hour dimension and DST

Hourly data is indexed by UTC (`ts_utc`, the interval start) and converted to
America/Los_Angeles only to pick days and to label hours. A Pacific operating day has 24 hours,
23 on the spring-forward day and 25 on the fall-back day (the first live 25-hour day the
forecaster meets is 2026-11-01).

| column | meaning | 24-hour day | 23-hour day | 25-hour day | unique within a day |
|---|---|---|---|---|---|
| `ts_utc` | interval start, UTC; the primary key and the only join key between hourly facts | | | | yes |
| `opr_date` | Pacific operating date | | | | |
| `hour_seq` | ordinal hour of the operating day | 1..24 | 1..23 | 1..25 | yes |
| `he_pt` | the forecaster's hour ending, Pacific clock hour + 1 | 1..24 | 1, 2, 4..24 | 1, 2, 2, 3..24 | no |
| `he_caiso` | OASIS `OPR_HR` | 1..24 | 1, 2, 4..24 | 1, 2, 25, 3..24 | yes |

Rules, each enforced by a test:

1. Facts are keyed and joined on `ts_utc` and take `opr_date`, `hour_seq` and `he_pt` from
   `dim_hour`. Nothing groups or joins by `(opr_date, he_pt)`, with one documented exception:
   `int_forecasts__naive_baselines` looks up "the same Pacific clock hour k days earlier" by
   date and clock hour, the later instant winning on the repeated hour, because that is the
   forecaster's rule and the parity test with its replay files needs it.
2. No expression depends on the session time zone. Pacific conversions go through the
   `market_time` macros (`at time zone`), UTC ones through `utc_date`, `utc_hour` and
   `hour_start_utc`. Every view of the project is queried under a UTC and a Pacific session by a
   test and must return the same rows.
3. Files keyed by Pacific date and row position (the forecast family) are stamped in Python by
   position inside the day: a complete block maps row i to the i-th hour of the day; a partial
   block on a day that is not 25 hours long maps through `he_pt`; a partial block on a 25-hour
   day cannot be resolved and lands with a null key, counted by a warn test. A naive Pacific
   timestamp cannot be turned back into an instant on the fall-back day.
4. Completeness is "rows = `hours_in_day`", never "= 24", and only for interior dates: the first
   and last Pacific date of every cache are partial because requests end at UTC midnight. The
   expected set is the calendar, so a missing day fails like a short one.
5. `outages_daily.ts_utc` is a calendar date labelled as UTC midnight: take its UTC date, never
   a Pacific conversion (which moves every report to the previous day). `ghg_allowance.ts_utc`
   is Pacific midnight: key on the operating date. Fifteen-minute intervals roll up with
   `hour_start_utc`. Open-Meteo radiation is labelled at the end of its averaging hour.

## Forecast family

### Issues and their status

Every issued forecast file is one row of `int_forecasts__issues`. Its `issue_status` is `live`
when it was issued at or before 10:00 Pacific on the day before delivery (the bid deadline,
`bid_deadline_utc`, correct across both DST changes), `late` after it, `untagged` for the two
files written before issue provenance existed, and `reissue_file` for a run that found a
pre-deadline file in place and wrote next to it. `horizon_days` is the target date minus the
Pacific date of the issue. A file is **position-eligible** when it is live, complete (one row per
hour of its day, every row stamped) and one day ahead: only those files become `live` rows of
`fct_forecast_hourly` and positions in the books. The scorecard counts untagged files as live;
the books do not, because by commit time those files were post-deadline runs.

### Sources and horizons

`fct_forecast_hourly` holds two sources. `live` rows are the position-eligible issues of the
production record, horizon 1. `replay` rows come from the replay the build runs with the
forecaster's own `replay` command, horizons 1 to 7, from the pinned start 2026-03-01 (the
walk-forward layer cold-starts there, so the output depends on it) to the last priced day, with
the seam-vintage weather of each horizon. Replay days on or before the bundle's `train_end` are
in sample and flagged; days the forecaster left partial (missing features) are flagged
`is_complete_day = false`. A row is **skill-eligible** when it is out of sample, its day is
complete and, in the error tables, its hour has a price.

`fct_forecast_error_hourly` puts every row next to the day-ahead price (`error_usd_mwh = p50 -
actual`, the band hit, the two persistence baselines: the same clock hour `horizon_days` earlier
and seven days earlier). `fct_forecast_error_daily` keeps the days whose every hour is
skill-eligible. On the morning after an issue the newest day has forecast rows, null actuals and
no daily row; once its prices are published it has one.

### Evaluation windows

Published numbers quote closed windows from the `evaluation_windows` seed and nothing else.
`dim_window_day` lists the days each window covers; `rpt_forecast_skill` joins the daily errors
to it where the window's basis equals the forecast source and reports hour-weighted MAE against
both baselines, bias, band coverage, the median daily MAE, the days that beat yesterday's price,
and the real span (`n_days`, `first_date`, `last_date`) against `n_days_in_window`.

| window | basis | meaning |
|---|---|---|
| `oos_selection` | replay | out of sample but used for model selection: optimistic |
| `oos_post_training` | replay | after training; the walk-forward layer was partly designed on its first week |
| `oos_pristine` | replay | no model or layer decision has seen these days |
| `oos_all` | replay | every out-of-sample replay day |
| `live_2026q3` | live | forecasts issued before the deadline; long gaps |
| `cy2023` .. `cy2026_ytd` | history | calendar windows for prices and the books; a report states its real span |

A window ends on or before the last complete day-ahead day and before the newest issued
forecast's target date, on every state the production loop leaves the data in. Right after the
morning issue for day D the prices of D are not published, so a window that reached D would be
closed on an evening snapshot and open on a morning one, and its numbers would move between the
two; the singular test `forecast__windows_covered` refuses such a window, and the newest issue
day stays a pending day outside every window.

## Ingest

### The source registry

`caiso_platform/ingest/registry.py` lists thirteen sources in one table. Four are platform
sources under `lake/raw/`, written by exactly one path, `ingest_one`: `fmm_lmp` (windowed,
OASIS, required), `resource_wx_solar` and `resource_wx_wind` (windowed, Open-Meteo) and
`resource_wx_sites` (a snapshot, replaced whole). Nine are external: the caches the forecast
loop writes under `data/` on the issue path (`lmp_dam`, `gas`, `ghg`, `load_fc`, `ren_fc`,
`outages`, `weather_prevrun`, `weather_history`, `weather_histfcst`). The platform audits them
with `check_one` and never writes them; `ingest_one` refuses them by name, so the forecast loop
stays the only writer of its own state store. Each spec names the file, the time column and
key, the grid step (`15min`, `1h`, `1D`, or `pt_day` for business-day data), the chunk size, the
default start, the default end offset from the current UTC date, a freshness bar, and the
fetcher as a dotted path imported at call time.

### Backfill semantics

`python -m caiso_platform ingest run --sources NAME [--start D] [--end D] [--mode missing|refetch]
[--lookback-days N] [--no-promote]`. Dates are UTC, `end` exclusive; `end` defaults to today
plus the source's offset (+1 for FMM: the current day is requested and OASIS returns what it
has published so far). `missing` requests only the chunks of the range with a complete UTC day
that is not fully present and not a known gap, so a second identical run makes zero requests and
an interior hole is repaired, whether it lies inside one chunk or across several. `refetch`
requests every chunk and upserts; rows of the fetch win on the key, a row counts as changed when
a price component changed, and `fetched_at_utc` moves on every row touched. Without `--start`,
`refetch` begins at `refetch_start`: the earliest of the first UTC date still holding a
provisional row, the day after the last complete day, and `end - 16` (`--lookback-days`); the
two weather files, which carry no fetch stamp, use the last two rules.

### Write, audit, publish, per chunk

`ingest_one` copies the dataset to `lake/derived/_stage/<run>/`, fetches one chunk into the
copy, runs `check_one` on it, and replaces the published files atomically only when the audit
holds no error; then the next chunk. A failed audit, an exception or a timeout leaves the
published files as the previous chunk left them, and a rerun fetches only what is still
missing. FMM history is fetched newest first so the chunks that matter most land first; chunks
that touch or follow the file's last day are fetched oldest first so the file grows
contiguously. OASIS requests are spaced by at least 5 s in the process, across sources.

A chunk that returns fewer intervals than its complete days x 96 is halved (25, 12, 6, 3, 1 days)
and retried until the walk finds the short day; a one-day chunk still short after one retry is
accepted and recorded in `lake/raw/fmm_lmp/known_gaps.csv`, which `missing` mode never requests
again and `refetch` does, and the chunk size then goes back to 25 days. The size stays reduced
only when a longer request was refused or came back a whole day short, the mark of a range limit
rather than a gap. A backward walk that meets an OASIS error document on its requested start
day, with nothing older in the file, records that day as the retention edge and stops; an error
document anywhere else (the daily refresh during an outage, a day inside the data, a day inside
the requested range) fails the run naming the chunk, because the request function does not
expose the error code and only the position tells the edge from an outage. The audit of a
chunk judges the chunk's own days; a short day elsewhere in the file is a warning on the run and
an error for `ingest check`, which a `missing` run over the hole repairs. Intervals that lack a
component or break `LMP = MCE + MCC + MCL + MGHG` (to 1e-4, at the published precision) are
quarantined to `lake/derived/_quarantine/`, counted, and leave their day a known gap until a
refetch fills it; a chunk with more than 1 % quarantined intervals is refused.

### The audit

`ingest check [--sources ...]` exits 1 on an error; a `warn:` item never fails. File present and
non-empty; header equals the registry (the three wide weather caches: time column only); time
column parses as tz-aware UTC; unique and sorted on the key; no gap on the expected grid in the
trailing 45 days (per site over its whole range for the long weather files, which must also
share their last stamp); GHG one row per Pacific date; outages at most 2 missing report days in
the trailing 30; FMM 96 intervals on every complete UTC day of the trailing 45 (during an
ingest, only the days of the chunk just landed can fail; the newest day is partial by
construction; a known gap is a warning) and the component identity on every row; the row count
did not shrink against the published file; freshness against the source's bar (warning only).

### Provisional and final

CAISO can correct a real-time price for five business days. The platform calls a row final when
the UTC date of the fetch that last confirmed it is at least `rt_final_after_days` (14) after the
interval's UTC date, which covers five business days across a holiday cluster, in
`fct_fmm_prices_15min` and in `refetch_start` alike; dates, not instants, so a refresh at a fixed
time of day settles whole days. Because the refetch start is driven by the data, refetch runs
weeks apart and a daily job both converge: no interval older than 16 days stays provisional (a
fake-clock test runs 30 daily refreshes and two 18 days apart). A run in `--mode missing` skips
every chunk whose days are all present, provisional or not, so it is never the refresh. An hour
with fewer than four intervals has no real-time price and is `missing`, never zero.

### Refreshing and committing FMM by hand

`python -m caiso_platform ingest run --sources fmm_lmp --mode refetch` (one or two requests on a
file refreshed daily), `python -m caiso_platform ingest check --sources fmm_lmp`, `make
warehouse`, then `git add lake/raw/fmm_lmp && git commit`. A refresh rewrites the current
year's file (about 2.4 MB) and moves `fetched_at_utc`; `git diff --stat` shows the vintage
change. A refresh that ends `ok=False` with `OASIS returned an error document` on a one-day
chunk is an outage (or, for a backfill, the retention edge reached mid-range): rerun it later;
nothing was written and no gap was recorded. A backfill meant to end at the edge starts at the
edge day, `--start 2023-08-01` today. After any change to `lake/raw/fmm_lmp/` that is not an
upsert through `ingest run` (a branch switch, a revert): `make clean`, or `python -m
caiso_platform dbt -- build --select fct_fmm_prices_15min --full-refresh`.

What the files hold: OASIS `PRC_RTPD_LMP` version 3, `market_run_id=RTPD`, node
`TH_SP15_GEN-APND`, from 2023-08-01, 25-day requests, one file per UTC year under
`lake/raw/fmm_lmp/TH_SP15_GEN-APND/`, no gap. OASIS retains about 39 months and the window rolls
daily, so the files are committed: the clean-clone build is offline.

## Orchestration

### Two pipelines that share files and nothing else

The **serving pipeline** is unchanged: `flows.py:caiso_daily_loop` on Prefect Cloud at 08:40
and 09:20 Pacific, with `.github/workflows/daily.yml` as backup and alarm. Sync, score, issue,
publish, check. No task runs before or after `publish()`, `flows.py` imports nothing from the
platform, and no dbt, DuckDB or analytics import is reachable from it. The forecaster ingests
its own nine inputs on the issue path; the platform audits them.

The **platform pipeline** runs after the issue window, reads the committed files and never
pushes: ingest what production does not (the four platform sources), audit every registered
source, produce the derived facts, `dbt build`, publish a summary. "One task per data source" is
met here, not by editing the production flow: production's ingest happens inside `predict`, and
splitting it would change the issue path.

```mermaid
flowchart LR
  A["08:40 PT, day D<br/>serving pipeline issues the forecast for D+1<br/>(Prefect Cloud; 09:20 retry; GitHub Actions backup)"]
  B["10:00 PT<br/>day-ahead bid deadline"]
  C["about 13:00 PT<br/>day-ahead results for D+1 published;<br/>scored by the next morning's loop"]
  D["21:30 UTC = 14:30 PDT / 13:30 PST<br/>platform refresh, fixed in UTC: FMM through the current UTC day,<br/>so Pacific day D-1 is complete (provisional until fourteen UTC days have passed);<br/>audit of the thirteen sources, facts, dbt build, summary"]
  A --> B --> C --> D
```

Analytics is downstream in time as well as in code: nothing the platform does runs before the
issue, and the real-time prices it completes belong to a day whose forecast the loop has
already scored.

### The Prefect flows

`caiso_platform/orchestration/prefect_flows.py` holds two flows, run through `make refresh
ARGS="..."` and `make backfill ARGS="..."` (the Makefile gives every run a private
`PREFECT_HOME` and no API variables, so they go to an ephemeral local API).

| flow | parameters | what it does |
|---|---|---|
| `platform-refresh` | `end`, `lookback_days`, `sources` (default: the four platform sources; an unknown or external name raises before any task), `ingest`, `build`, `docs`, `soft_ingest` | one `ingest_source` per platform source, `mode="refetch"` from `refetch_start` for the window sources and a whole-table replace for the snapshot; `check_source` for all thirteen; `build_facts`, `dbt_build`, `dbt_source_freshness`, `publish_summary` |
| `platform-backfill` | `start`, `end`, `sources` (window sources only), `mode`, `build` | one `ingest_source` per `chunk_windows` window of `[start, end)`, visible progress and the natural retry unit; a window that fails stops its source and the next source still runs; with `build`, the build tasks and the summary |

| task | run name | retries / delay / timeout | body |
|---|---|---|---|
| `ingest_source` | `ingest-<source>`, backfill `ingest-<source>-<window start>` | 1 / 60 s / 1,200 s | `core.ingest_one`; fails when the result is not `ok`. The request helpers already retry four times inside, so one more would multiply a dead OASIS; no result cache, since a cache hit would skip the file write while reporting success |
| `check_source` | `check-<source>`, one per registered source | 0 / - / 120 s | `core.check_one` on the published file; a platform source with an error-severity problem fails the task; an external source reports (the forecast loop owns the file) and the summary carries the problems |
| `build_facts` | `build-facts` | 0 / - / 900 s | `build.run_facts`; deterministic, a retry cannot help |
| `dbt_build` | `dbt-build` | 0 / - / 1,200 s | `build.dbt_build` (deps if missing, build, run-results copy, docs, manifest timings); the `dbt-build` table artifact from the run results; a non-zero exit fails the task naming the failed nodes |
| `dbt_source_freshness` | `dbt-source-freshness` | 0 | `dbt source freshness`; warn-only, never fails |
| `publish_summary` | `publish-summary` | 0 | `lake/derived/exports/ingest_summary.json` (one object per source) and `pnl_summary.md` (data-through per price source, the last 14 operating dates of the book-of-record strategies with their settlement status, every warning); the `ingest-summary` table artifact |

Sources run in a plain sequential loop with `return_state=True`, never `.map`: OASIS wants
spaced requests (the core's throttle, not a concurrency limit), a task timeout interrupts a
blocking call only for a direct call on the main thread, and a flow that merely waits on
futures ends green with failed tasks inside. Every state is inspected. Neither flow carries a
`timeout_seconds` of its own: Prefect interrupts a call from a SIGALRM handler that it installs
only when none is there yet, and a flow timeout installs one first, which demotes every task
timeout inside it to a watcher thread that lets a hung request run to its end before the task
is marked TimedOut and retried whole (a flow test with a sleeping ingest and a one-second task
timeout holds both attempts to the second). A run is bounded by its task timeouts: one hung
OASIS source costs at most 2 x 1,200 s + 60 s, and the scheduled job's `timeout-minutes` is the
outer bound.

**Failure policy.** The flow ends `Failed` when a required source (`fmm_lmp`) failed its ingest
or its audit, or when the dbt build failed; it ends `Completed` with a message (state name
`CompletedWithWarnings`) naming an optional source that failed and every external source whose
audit reported a problem; a clean run ends `Completed` with a one-line count. Never a silent
green. With `soft_ingest` (the scheduled read-only job, where a flaky OASIS must not paint the
day red) a failed required source is downgraded to the same message, the build proceeds on the
committed data and the summary carries the warning. A dbt failure always fails the flow. The
summary files are written whichever way the run ends, so the job summary says what happened.

**Where dbt runs, and why as a subprocess.** By hand (`make warehouse`), in the `platform` job of
`ci.yml`, as the `dbt-build` task of `platform-refresh`, as `build_warehouse` in the Flyte
variant, and in the ad hoc simulator build; always through `build.dbt_build`, never inside
`caiso_daily_loop`, never before an issue, never as parallel tasks against one DuckDB file, and
no production requirement file installs it. dbt-duckdb resolves its relative paths against the
process cwd, so the only form immune to the caller's cwd is a subprocess with cwd =
`warehouse/`; the child releases the DuckDB lock when it exits, dbt's global state and logging
stay out of the flow process, and the flows module imports without dbt installed.

**Isolation from Prefect Cloud is enforced, not assumed.** A logged-in profile under `~/.prefect`
supplies a Cloud URL and key to any process that imports Prefect without an explicit home. The
Makefile exports a private `PREFECT_HOME` under the gitignored `lake/derived/` and unexports
`PREFECT_API_URL` and `PREFECT_API_KEY` for every recipe; `tests/conftest.py` isolates the test
session at import time; and `caiso_platform/orchestration/__init__.py` points a bare interpreter
at a fresh temporary home before Prefect is imported unless `PREFECT_HOME` or `PREFECT_API_URL`
is already set or `CAISO_PLATFORM_USE_PREFECT_PROFILE=1` asks for the profile on purpose. A
subprocess test with a home holding a profile shaped like a logged-in one shows the flows never
see it.

### Deployed and documented

| thing | status |
|---|---|
| Prefect Cloud `caiso-daily-loop/daily` | live, unchanged; the only deployment `prefect.yaml` names |
| GitHub Actions `daily.yml` | live, unchanged: backup and alarm |
| `ci.yml` | pull requests, manual dispatch and code pushes to `main` (data commits are excluded by `paths-ignore`); read-only |
| `platform-refresh.yml` | daily at `30 21 * * *` UTC (14:30 PDT, 13:30 PST: after the bid deadline and the usual day-ahead publication all year) and on dispatch; `contents: read`; its own concurrency group; job timeout 60 minutes (the ingest task is cut at 1,200 s and retried once after 60 s, so one hung OASIS source costs at most 2,460 s, and the install, the audit, the build and the docs need the rest; a shorter limit would paint a slow day red). Runs `make refresh ARGS="--docs --soft-ingest"` against the Makefile's ephemeral Prefect API (`PREFECT_API_URL` and `PREFECT_API_KEY` are left unset, never set to empty strings, which makes Prefect's events worker fail), so FMM is caught up in the runner's checkout only; appends the PnL summary to the job summary; uploads the exports, the build manifest, the run results and the static dbt docs for 14 days; asserts that nothing the production loop stages was touched. An ingest failure proceeds on the committed data with a warning; freshness is warn-only; only an error-severity dbt test fails the job |
| `rehearse-issue.yml` | on the `rehearse-issue` label of a pull request, and by dispatch with two refs; read-only |
| Prefect deployments for the platform flows | none, and no deployment file for them; see below |
| Committing refreshed FMM or resource weather | by hand (section above), at least every few weeks: the scheduled job's request range grows by one day per day since the last commit, one request per 25 days. No automation pushes to `main` |
| Flyte launch plan | serialised by `pyflyte package` in the `flyte` CI job; never registered |

**Deploying the platform flows to a Prefect worker, and why not on the managed pool.** A
deployment would be `prefect deploy caiso_platform/orchestration/prefect_flows.py:platform_refresh
--name refresh --pool <a process or docker pool with this repository checked out and
requirements-platform.txt installed> --cron "30 21 * * *"` against the chosen profile
(`CAISO_PLATFORM_USE_PREFECT_PROFILE=1`), with `platform_backfill` registered the same way and
run by hand with its dates. Not on the managed pool: its container is ephemeral and starts
from a fresh clone, so a refresh there writes nothing durable (the warehouse and the exports
die with the container, and the flows never push), and its minutes are the same free-tier
allowance the issue path draws on. A read-only Actions job keeps the artifacts, cannot contend
with the issue run, and costs nothing new, which is why the schedule lives there.

### The Flyte variant

`caiso_platform/orchestration/flyte_workflows.py` wraps the same ingest core and build in
flytekit 1.16 tasks that exchange typed artefacts instead of sharing a directory, so the same
code is correct with one container per task: `fetch_fmm_window(start, end, as_of) -> FlyteFile`
(one OASIS request as a CSV of parsed rows, spaced from the request before it by the core's
throttle, since local execution runs every task body in one process; on a cluster each task is
its own container and the spacing between tasks is the platform's to enforce; intervals the
parser quarantines are counted and dropped, the core's halving, quarantine landing and
known-gap record are not reproduced, and a day they leave short fails the audit when it lies
in the file's trailing 45 days; cached, because its inputs decide its output: `as_of` is a
constant for a window that closed more than `rt_final_after_days` before `today`, so a closed
window is memoised, and today's date for a younger one, so provisional data never is),
`upsert_fmm(base, parts, fetched_at) -> FlyteDirectory` (a copy of the whole `fmm_lmp`
directory with every part upserted through `fmm.upsert_rows`), `check_fmm(raw) -> list[str]`
(`check_one` on a lake assembled from the artefact, `known_gaps.csv` read from the parent of the
node directory, so a known short day is a warning here too), `build_warehouse(raw, problems) ->
FlyteFile` (refuses a blocking problem; builds from a temporary lake with the artefact in place
of `fmm_lmp` and the committed weather next to it; returns the PnL summary). `backfill_wf` is
`@dynamic` because the window list is only known at run time; `refresh_wf` plans the window from
the artefact with `refetch_start` and runs backfill, audit and build; `scheduled_refresh_wf`
takes the kickoff time, and the launch plan `caiso_platform_refresh` puts it on
`CronSchedule("30 21 * * *")`. flytekit cron has no timezone, so that is UTC and shifts by an
hour in Pacific time across DST.

The Flyte workflows run by local execution (`pyflyte run`, and the `flyte` CI job). They have
never been registered to a cluster. Retries and per-task containers are cluster features (local
execution runs a `retries=2` task once); the committed `data/` and the resource weather would
ship in the image. flytekit needs Python below 3.13, so it has its own requirements file,
`requirements-flyte.txt`, and its own CI job; every local run sets `HOME` to a scratch
directory, or flytekit creates `~/.flyte/`.

```bash
# offline: the audit of the committed directory (also run by the flyte CI job)
HOME=$(mktemp -d) pyflyte run caiso_platform/orchestration/flyte_workflows.py check_fmm --raw lake/raw/fmm_lmp
# real OASIS requests: three days upserted into a copy of the directory, returned as an artefact
HOME=$(mktemp -d) pyflyte run caiso_platform/orchestration/flyte_workflows.py backfill_wf \
    --start 2026-09-01 --end 2026-09-03 --base lake/raw/fmm_lmp --today 2026-10-02
# on a Python-3.13-only machine
uv run --no-project --python 3.12 --with-requirements requirements-flyte.txt pyflyte run ...
# every task, workflow and the launch plan serialise without a cluster
HOME=$(mktemp -d) pyflyte --pkgs caiso_platform.orchestration.flyte_workflows package --image caiso:dev
```

## Testing

### Tiers

| tier | path, marker | content | environment |
|---|---|---|---|
| platform unit | `tests/platform` (`make test`) | pure functions on synthetic inputs: upsert and atomic writes, the audit rules, throttle spacing, landing on 23-, 24- and 25-hour files, bid rules, the dispatch LP's state-of-charge recursion and control totals, simulator physics, the Prefect flows on the shared harness with fake fetchers | dev environment (`requirements-dev.txt`), offline, Python 3.12 and 3.13 |
| dbt | inside `dbt build` (`make warehouse`) | keys, contracts, relationships, DST completeness of interior days, reconciliations, and unit tests on hand-made rows for the business rules | dev environment |
| warehouse | `tests/warehouse`, `-m warehouse` (`make test-warehouse`) | two builds per session into temp directories (the committed files and the morning state), then Python-versus-SQL parity for every book, the report round trip, the session-zone test over every view | dev environment |
| forecaster, durable | `tests/estimator` (`make test-estimator`) | parser, cache and fetch-path unit tests, `_emit_forecast`, the production anchors | issue-path environment: `requirements.txt` with `constraints.txt`, pytest and prefect; no DuckDB, dbt or pyarrow, which is itself the proof the issue path needs none of them |
| production contract | `tests/prod_contract` (`make safety`) | the production-safety checklist as code | the same |
| refactor proof | `tests/refactor_proof` (`make verify-split`) | the frozen reference copy of the forecaster, the pure-move verifier, the differential suite, the hash lock | the same |
| flyte | `-m flyte` (`make test-flyte`) | the workflows as functions, the launch plan, `pyflyte package` | Python 3.12 with `requirements-flyte.txt`, `HOME` redirected |
| slow, network | `-m slow`, `-m network` | the forecaster's `selftest` differential; one real FMM day and one real Open-Meteo day | excluded by default |

A plain `pytest` deselects `slow`, `network`, `warehouse` and `flyte`; every default test is
offline and deterministic. `tests/conftest.py` imports only the standard library and pytest
(it must load in the issue-path environment) and isolates the session before anything imports
Prefect: a fresh `PREFECT_HOME`, no API variables, `OMP_NUM_THREADS=1`. Every test module name
carries its directory's prefix because the tree is collected without packages.

### The forecaster's three tiers

The forecaster is characterised by three tiers with different lives.

**Refactor proof** (`tests/refactor_proof`, `make verify-split`, CI job `refactor-proof`). It
exists to accept one change, a pure move of `caiso_dam_estimator.py` into a package, and is
deleted once that change has issued in production, or with the first intentional change to the
forecaster if that comes first ([`operations.md`](operations.md)). Its
oracle is `reference/caiso_dam_estimator_9fd8376.py`, a byte-identical copy of the forecaster as
it issues today; the copy is never imported under the production name. `proof_verify.py` proves
that the root script plus the package is a pure move of that copy: every function and constant
exactly once with identical source, nothing else at top level and no import that rebinds a moved
name, the shim re-exporting every function as the object its `def` created and every constant
with the reference's value, and, for every moved function, every global it loads bound to the
shim's export for a moved name and to the reference module's binding otherwise, with no
module-level binding at all for a name the reference resolves as a builtin (a `from datetime
import time` where `import time` stood, or a `from numpy import min` above a `min(date, end)`,
passes every offline run and fails only on a network path; the binding rule sees both). The
differential suite runs both scripts as subprocesses on the committed data, one thread, sockets
blocked, and requires byte-identical stdout and files over five replays (both DST days, k=1/3/7,
ERA5), compare, backtest, every help page, a frozen-clock predict on the newest weather snapshot
and four frozen evaluates; `selftest` is behind `-m slow`. The hash lock keeps `flows.py`,
`daily_loop.py`, `daily_loop.sh`, `prefect.yaml`, `requirements.txt`, `daily.yml`,
`battery_sim.py` and `exp_bundle_value.py` byte-identical while the proof lives.

**Durable forecaster tests** (`tests/estimator`, `make test-estimator`, CI job `estimator`).
Unit tests for what no offline command reaches: the five OASIS parsers, the retry, chunk and
resume logic, the outage workbook, the Open-Meteo JSON and its retry branch, the cache round
trip, `_emit_forecast` around the bid deadline; and the production anchors, which replay
production's own committed outputs on a `git archive` of `ANCHOR_COMMIT`: the frozen-clock
`predict` reproduces the issued forecast for 2026-08-27 byte for byte, four frozen `evaluate`
runs leave `scorecard.csv` and `reissues.csv` unchanged, `backtest` reproduces the committed
routing, and a k=1 replay over a closed window gives the same bytes on the anchor data and on
the current data (cache growth does not move a closed window, which is what keeps
`report-check` green as production appends). The anchors need history; in a shallow clone or a
clean export they skip with the reason, and `CAISO_HISTORY_REPO` names a repository that has it.

**Production contract** (`tests/prod_contract`, `make safety`). The production-safety checklist
as code: entry points and recorded CSV headers, the Prefect entrypoint loaded from a foreign cwd,
the import boundary and the lean import, the facade names the legacy scripts use, requirements
and root-name rules, workflow permissions, `.gitignore` against everything production stages,
the daily loop and the flow with git and the forecaster stubbed, and the rollback script
rehearsed on a temporary repository pair.

Running them: `make test-estimator` (under three minutes), `make verify-split` (under four),
`make safety`, `make test-estimator-full` for the slow tier too. All of it runs in the issue-path
environment, `pip install -r requirements.txt -c constraints.txt pytest prefect`, which is
itself the proof that the issue path needs nothing else. `scripts/rehearse_issue.py --offline
--candidate . --work <dir>` is the offline self-check of the issue rehearsal; the labelled
workflow `rehearse-issue` runs the real thing on a pull request in the afternoon.

### The clean-export acceptance

`scripts/acceptance.sh` is the release check, run by hand before a merge (`make acceptance`); no
workflow runs it. On a `git archive` export of `HEAD` it repeats the steps of the `platform` CI
job except the static docs, with the lint added and the whole default test tree in place of the
platform tier: `git init` in a temp directory, then the lint, `make test-all`,
`make warehouse`, `make dbt-parse`, `make test-warehouse` (both builds), a second
`make warehouse` (the warehouse is rebuilt from files, so it must also pass), the `simulate`
command, `make report-check catalog-check`, and finally the assertion that the tree is clean
and `git add --dry-run forecasts data models daily_loop.sh` prints nothing. It ends with
`ACCEPTANCE OK`.
