# Architecture

The repository holds a day-ahead price forecaster that issues in production every morning, and
the data platform around it: a DuckDB warehouse built by dbt from committed files, fact builders
in Python, simulated books settled in SQL, and the reports whose numbers the README quotes.
This page is the data model; `warehouse/README.md` is the operating manual of the dbt project.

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
walk-forward layer existed; the build runs its own replay), `weather_history.csv` (ERA5
reanalysis, hindsight the production model never sees), `weather_histfcst.csv`, the live weather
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

## Orchestration

## Testing
