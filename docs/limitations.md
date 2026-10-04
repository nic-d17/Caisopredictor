# Limitations

What the numbers in [`results.md`](results.md) do and do not stand for. Every item here is a
property of the code as it is; where a figure could mislead without it, the caveat also travels
with the row in `rpt_published_metrics`.

## Positions and settlement

- Every position is a simulated paper position: price-taker, 1 MW for the virtual bids, settled at
  the SP15 trading hub. Nothing here was bid, awarded, metered or settled with CAISO.
- Fees, grid management charges, uplift and collateral are not modelled; the `fee_scenarios` seed
  carries one assumed haircut next to the gross figures, and the flexible-ramp term on virtual
  awards is not modelled at all.
- One hub price for everything: no nodal basis. A physical resource's revenue at its own node is
  overstated or understated by an unmeasured amount; desert solar nodes clear below the hub in
  solar hours, so hub pricing flatters solar.
- Physical assets are assumed to deliver their day-ahead schedule exactly: no real-time
  deviations, no ancillary services, no resource adequacy or capacity revenue. The battery resets
  its state of charge every day, commits a self-schedule on a point forecast where a real resource
  submits economic bids the market optimises against cleared prices, and can charge and discharge
  in the same hour at deeply negative prices.
- Price-correction make-whole payments and real-time re-optimisation of the battery's schedule
  are not modelled.
- Supply plants are curtailed with perfect foresight against the cleared day-ahead price, which is
  what an offer floor does in the day-ahead market; a plant is assumed not to move prices.
- There is no energy-sales book: the repository holds no customer load, so the retail side of an
  energy supplier is absent and the books are merchant positions only. The three books are
  independent simulations of different sizes and are never summed into a portfolio.
- Price impact: 1 MW at a hub against thousands of cleared virtual MW is small, and the assumption
  fails for size. Trading figures are never scaled by MW.

## Prices and vintages

- Real-time prices (the fifteen-minute market) are re-fetched until final, fourteen UTC days after
  the interval, and flagged `provisional` until then; HASP and five-minute prices are not used.
- Day-ahead prices are a first fetch that the forecast loop's cache never revises, so a later
  price correction is not in the books.
- The price history begins in April 2023 for the day-ahead market and in August 2023 for the
  fifteen-minute market, so the earliest history window is partial for the trading book and every
  report states its real span.

## Samples and windows

- The samples are small: the out-of-sample replay days of `oos_all`, of which `oos_selection`,
  the first window, selected the model, and the live days of `live_2026q3`, which have long gaps
  (the day counts are in the README results block and on `results.md`). A forecast-driven
  window is never annualised and a trading result is read with its daily t-statistic, never as a
  gross figure against zero.
- The live window predates the Prefect deployment that schedules the forecast loop now
  (`git log -- prefect.yaml`). The schedulers before it, a job on a workstation and a
  late-starting Actions cron, missed the issue window on most mornings, which is where the
  window's gaps come from.
- A market redesign (the extended day-ahead market and the day-ahead market enhancements, from
  2026-05-01) and a change of the load and renewable forecast vintage (2026-07-06, from a bulk
  archive fetch to daily fetches two days ahead) sit inside the evaluation windows.
- Replay is a reconstruction from archived inputs whose publication times are assumed: gas and
  GHG indices as published by the issue morning, the two-day-ahead load forecast and the day-ahead
  renewable forecast as the archive holds them, the issue day's outage report, and the seam rule
  for forecast-vintage weather.
- Live rows are the production issues that count as positions: complete, time-stamped files
  issued the day before delivery and before the deadline, on the days of the live window that
  have one. The two files written before issue stamps existed and the files stamped after the
  deadline are excluded from the live rows and from the books, which is stricter than the
  forecaster's own scorecard, and no issue for a day after the window's end is quoted.
- The per-kW-year figure of the storage book exists on full calendar years only, and uses 365 days
  even in a leap year, the definition `battery_sim.summarize` uses.

## Platform

- The platform refresh is a daily batch after the bid deadline; each morning issue adds a
  `pending` position-day to the daily PnL table, which settles as its prices arrive.
- The forecaster's nine input caches are written by the forecast loop on the issue path; the
  platform audits them and can neither repair nor re-fetch them.
- The Flyte workflows run by local execution (`pyflyte run`, and the `flyte` CI job). They have
  never been registered to a cluster.
- `requirements.txt` is unpinned; the exact versions the models were validated with are in
  `constraints.txt`.
- The incremental real-time price table keeps rows its source lost until `make clean` or a
  `--full-refresh`; a drift test turns that state into a red build rather than a wrong number.
- The "history" weather cache of the forecaster is the Open-Meteo archive's best-match model, not
  ERA5; it is not in the warehouse.

## Simulated plants

- Simplified physics: PVWatts-style PV with a generic single-axis tracker and inverter curve, a
  generic wind power curve with one multiplicative loss; no incidence-angle, spectral, bifacial,
  shading, snow, wake, icing or hysteresis model; no degradation over time.
- One weather grid point per plant, from one weather model each (ECMWF IFS for irradiance, HRRR
  for 80 m wind). Wind is materially less certain than solar.
- The shape validation compares a simulated plant with the SP15 fleet forecast: shape and timing,
  not absolute energy.
