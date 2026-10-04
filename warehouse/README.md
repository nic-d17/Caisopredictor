# Warehouse

A DuckDB warehouse built by dbt from the committed files: the production caches under `data/`
and `forecasts/`, the platform's raw lake under `lake/raw/`, and the fact files Python lands under
`lake/derived/`. The database file `warehouse/caiso.duckdb` is derived and gitignored; it is
rebuilt from a clean clone by one command.

## Running it

```
make warehouse            # python -m caiso_platform build: fact steps, then dbt build
make dbt ARGS="build --select marts.forecast"      # any dbt command, with the right cwd and vars
make dbt-parse            # dbt parse --warn-error --no-partial-parse: deprecations are errors
make test-warehouse       # the pytest reconciliations, on both data states (see below)
make clean                # drop target/, logs/, the database and lake/derived
```

The fact steps come first for a reason: the `forecaster` sources read Parquet files that
`python -m caiso_platform facts` writes (`replay` runs the forecaster's own replay command for
horizons 1 to 7, about 23 s; `forecasts` lands the issued, scored and replay rows with a UTC key,
about 2 s). A bare `dbt build` needs `make facts` to have run once; `make warehouse` does both.
Every dbt command runs with the working directory set to `warehouse/` and absolute `--vars`,
because dbt-duckdb resolves the database path and every `read_csv` location against the process
cwd. The profile is in-repo (`profiles.yml`, target `dev`, session `TimeZone: UTC` through
`settings:`, never `config_options:`, which would download the ICU extension); `dbt deps` runs
only when `dbt_packages/` is missing. `--full-refresh` rebuilds every model from scratch; with the
one incremental model below it is the way to discard rows whose source rows are gone.

`dbt build` runs without `--warn-error`: warn-severity tests are expected to warn on known
upstream defects, and the flag would turn them into failures.

## Conventions

- **Names.** `stg_<source>__<entity>` (rename, cast, units; no joins), `int_<area>__<what>`,
  `dim_`, `fct_`, `rpt_`. Prices are `*_usd_mwh`, power `*_mw`, energy `*_mwh`. Singular tests
  under `tests/<area>/` are named `<area>__<what>.sql`; a docs block defined outside
  `models/docs.md` is named `<folder>__<name>`; dbt unit tests are named `<model>__<case>`. These
  prefixes exist because dbt's test and docs namespaces are global.
- **The key of every hourly fact is `ts_utc`**, the interval start as a `TIMESTAMPTZ` instant.
  Facts join on it and take their calendar labels from `dim_hour`, never recomputing them.
- **Three hour labels.** `hour_seq` is the ordinal hour of the Pacific operating day (1..23,
  1..24 or 1..25: unique, gap-free; with `opr_date` the only local-time key). `he_pt` is the
  forecaster's hour ending, Pacific clock hour + 1: it skips 3 on the spring-forward day and
  repeats 2 on the fall-back day, so it is a label and never a join key. `he_caiso` is the OASIS
  `OPR_HR` numbering, where the repeated hour is 25. The one documented exception to "never key
  on `(opr_date, he_pt)`" is `int_forecasts__naive_baselines`, which looks up "the same Pacific
  clock hour k days earlier" exactly as the forecaster does, the later instant winning on the
  repeated hour.
- **No expression may depend on the session time zone.** The profile pins the session to UTC,
  but a reader who opens the file with another session must see the same rows, so every
  conversion is explicit: Pacific through the `market_time` macros (`to_market_time`,
  `operating_date`, `hour_ending_clock`, `hour_seq`, `bid_deadline_utc`), UTC through
  `utc_date`, `utc_hour` and `hour_start_utc`. Never `cast(ts as date)`, `hour(ts)` or
  `date_trunc('hour', ts)` on a `TIMESTAMPTZ`, and never compare a `TIMESTAMPTZ` with a bare
  string literal (write `timestamptz '2026-08-26 00:00:00+00'`). `tests/warehouse/test_core_build.py`
  queries every view under a UTC and a Pacific session and requires the same rows.
- **Completeness is "rows = `hours_in_day`"**, never "= 24", and only for interior dates: the
  first and last Pacific date of every cache are partial because requests end at UTC midnight.
  The generic test `complete_operating_days` takes its expected set from `dim_date`, so a day
  with no rows at all fails like a short one.
- **Files keyed by date and row position** (the forecast family) get their `ts_utc` in Python
  by row position inside the Pacific day (`caiso_platform.facts.forecasts`), because DuckDB
  exposes no row number and maps both `01:00` rows of the fall-back day to one instant. dbt
  recomputes the instant from `(target_date, hour_seq)` through `dim_hour` and a test requires
  the two derivations to agree.
- **Casts under contracts.** DuckDB literals such as `20.0` are `DECIMAL`; a model with
  `contract: {enforced: true}` must cast literals and arithmetic to `double`, and null columns
  to their declared type (`cast(null as timestamptz)`). `hours` and `days` are DuckDB keywords.
- **Generic test arguments** are nested under `arguments:`; test filters go under
  `config: {where: ...}`.
- **Test severity.** Structural invariants (keys, contracts, reconciliations, DST completeness
  of interior days, the containment of the load and renewable caches in the priced range) are
  errors. Value ranges on the production caches warn: a $50 gas day or a 5,000 $/MWh hour is a
  market event. Known upstream defects are held at their profiled count on the profiled range
  (before 2026-08-26) and warn on newer rows, so the first new artefact upstream does not fail
  a build and a regression on known data does.
- **Two data states.** Every warehouse test session builds twice: on the committed files and on
  the morning state (`tests/warehouse/core_steady.py`: the price cache cut at Pacific midnight
  of the newest issued forecast's day, that day unscored), which is how production leaves the
  files after an ordinary morning issue. Every evaluation window ends before the newest issue
  day, so every window is closed on both and every assertion is a property of one build.

## SQL style

Lower-case keywords, one column per line, CTEs named for what they hold, a comment at the top
of every model saying what it is and why the non-obvious choice was made (the comment is the
place for the rule, the YAML description for the reader). Joins on `ts_utc` use `using`. Column
aliases line up in a block when a block has more than a few of them. Window and aggregate
functions over a Pacific day partition by `opr_date`, never by `(opr_date, he_pt)`. The one
exception to one column per line is `rpt_published_metrics`, which a test holds under 200 lines
whatever the row count, so its select lists are packed.

## Materialisation

Measured on the committed data with the core and forecast layers alone (`make warehouse`: 33.5 s
wall, of which the replay is 22.7 s, the landing 1.8 s and dbt 8.5 s; dbt's own figure for 223
nodes is 4.4 s). Row counts and seconds per model from `target/run_results.json`.

| layer | models | materialisation | rows | seconds |
|---|---|---|---|---|
| seeds | `weather_sites`, `evaluation_windows`, `strategies`, `battery_assets`, `supply_resources`, `fee_scenarios` | table (schema `seeds`) | 11, 9, 11, 1, 4, 2 | < 0.1 each |
| staging, `caiso` | six `stg_caiso__*` views over `read_csv` of the production caches | view | 29,904 hourly rows (prices, load, renewables), 29,863 (gas), 1,244 (GHG days), 1,241 (outage reports) | 0.2 to 0.4 to create; re-read on every query |
| staging, `open_meteo` | `stg_open_meteo__weather_prevrun` | **table** | 1,731,576 (22,488 hours x 11 sites x 7 leads) | 2.1 |
| staging, `forecaster` | three `stg_forecaster__*` views over the landed Parquet | view | 528 issued rows, 552 scored rows, 29,798 replay rows | < 0.1 |
| intermediate, `forecast` | `int_forecasts__issues`, `int_forecasts__naive_baselines` | view | 22 files; 209,328 (29,904 hours x 7 horizons) | < 0.1 |
| marts, `core` | `dim_hour`, `dim_date`, `dim_window_day`, `dim_weather_site`, `fct_dam_prices_hourly`, `fct_dam_prices_daily`, `fct_weather_forecast_hourly`, `fct_market_fundamentals_hourly` | table | 43,824; 1,826; 1,620; 11; 29,904; 1,247; 1,731,576; 29,904 | 0.1 to 0.3 each |
| marts, `forecast` | `fct_forecast_hourly`, `fct_forecast_error_hourly`, `fct_forecast_error_daily`, `rpt_forecast_skill` | table | 30,206; 30,206; 1,000; 29 | < 0.2 each |

The layers built on top of these (`caiso_rt` staging and the `prices` marts, the `positions`
staging and the `pnl` intermediate and marts, the `resources` staging and the `supply` marts,
`reporting`) are listed with their keys, materialisations and test counts in `MODELS.md`; the
build time of the whole project is the `build_seconds` figure the results page quotes.

The only heavy model is the weather staging table: it casts the 385 value columns of the
36 MB previous-runs file to double (the sniffer types integer-looking columns as `BIGINT`),
unpivots with `include nulls` (the default drops the 319 null cells and a row-count test would
miss them), parses the column names once over a single row and joins them back, then pivots
the five variables into columns. As a view it would re-parse the file on every read.

## Day-ahead and real-time prices

Two price tables exist on purpose. `fct_dam_prices_hourly` holds the day-ahead price only and is
built from the production cache alone: the forecast family, the fundamentals and every
day-ahead-settled book read it and do not depend on the real-time ingest. `fct_prices_hourly`
adds the fifteen-minute-market price averaged to the hour (`int_prices__fmm_hourly`), the
day-ahead/real-time spread and the real-time price status, and is the one price table the
trading book reads.

## Incremental models

`fct_fmm_prices_15min` is the one incremental model (`delete+insert` on
`(node, interval_start_utc)`, contract enforced), and through `int_prices__fmm_hourly` it is the
one real-time price store the books read. Its filter is a load-time watermark,
`fetched_at_utc >= max(fetched_at_utc)` of the table, not an event-time lookback. The
counter-example: with `opr_date >= max(opr_date) - 16 days`, a backfill that lands 2024 after
2025 and 2026 inserts nothing (every 2024 date is older than the lookback), and a correction
OASIS publishes for an interval 20 days old is dropped the same way; the fetch stamp moves on
exactly the rows a fetch wrote or confirmed, whatever their date. `>=` rather than `>`: a build
between two chunk promotions of one run must not miss the later chunk, which carries the same
stamp. `coalesce(max(...), epoch)`: an empty source leaves an empty table instead of an error.
`delete+insert` never deletes a row its source lost, so the singular test
`prices__fmm_15min_matches_files` compares the table with the staging view on every build and
fails the build on any phantom, missing or differing row, naming `make clean`;
`tests/warehouse/test_prices_incremental_parity.py` lands an older tranche with a later stamp
and one corrected row and requires the incremental result to equal a full refresh. The hygiene
rule: `make clean` (or `--full-refresh`) after any change to `lake/raw/fmm_lmp/` that is not an
upsert through `ingest run` (a branch switch, a revert); a refresh through `ingest run` needs
neither. Every other model is a view or a table rebuilt from files on every build.

## Layout

```
warehouse/
  dbt_project.yml  profiles.yml  packages.yml  package-lock.yml
  macros/        generate_schema_name, market_time, prices, windows, ledger
  models/
    docs.md                      shared docs blocks (ts_utc, opr_date, hour_seq, he_pt, ...)
    staging/<source>/            _<source>__sources.yml, _<source>__models.yml, stg_<source>__*.sql
    intermediate/<area>/
    marts/<area>/                _<area>__models.yml, optional _<area>__docs.md
  seeds/                         configuration as data, read by Python through caiso_platform.seeds
  tests/<area>/<area>__*.sql     singular tests;  tests/generic/  the generic tests
```

The schemas are exactly `seeds`, `staging`, `intermediate` and `marts` (a `generate_schema_name`
override); the catalog is `caiso`. Open the file read-only while nothing else holds it:
`duckdb.connect("warehouse/caiso.duckdb", read_only=True)`, then `set TimeZone = 'UTC'` if you
want the stored instants printed as UTC. Any other open connection blocks dbt, and dbt blocks
every reader while it runs.
