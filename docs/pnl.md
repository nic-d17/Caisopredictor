# PnL: the three simulated books

Every position in this repository is a simulated paper position, price-taker, settled at the
SP15 trading hub (`TH_SP15_GEN-APND`), before fees and uplift. Python decides what the position
is from information available before the 10:00 Pacific bid deadline of the day before delivery;
every dollar is computed in the warehouse (`warehouse/models/intermediate/pnl/`,
`warehouse/models/marts/pnl/`) and reconciled against an independent Python reference.

## Books

| book | asset | Python emits | the warehouse does | settlement basis |
|---|---|---|---|---|
| `trading` | `virtual_sp15_1mw`: 1 MW convergence bids at the hub | one bid per hour and side: size and limit price (`virtual_bids`) | clears each bid against the published day-ahead price, liquidates the award at the fifteen-minute market, writes two legs | day-ahead LMP on the award; the simple mean of the four FMM LMPs of the hour on the liquidation |
| `storage` | `bess_sp15_100mw_4h`: 100 MW / 400 MWh, round-trip efficiency 0.86, one cycle a day, $3/MWh degradation, 50% initial state of charge (the `battery_sim.py` defaults, in the `battery_assets` seed) | the hourly charge, discharge and state of charge of the daily LP committed on a decision price (`battery_dispatch`), with per-day control totals | day-ahead energy legs for charge and discharge, a non-cash degradation leg | day-ahead LMP; the committed schedule is a day-ahead schedule delivered exactly |
| `supply` | four hypothetical 100 MWac resources, two solar and two wind ([`simulator.md`](simulator.md)) | hourly potential generation | applies the strategy's offer floor, one day-ahead energy leg | day-ahead LMP on simulated generation: the day-ahead schedule equals realised generation |

The books are independent simulations of different sizes. Reports show them side by side
(`rpt_pnl_book_monthly`) and never sum them into a portfolio. There is no retail load book: the
repository has no customer load.

## Sign convention

| quantity | unit | positive means |
|---|---|---|
| `position_mw` | MW | supply into the market: a virtual supply award, discharge, generation. Negative: a virtual demand award, charging |
| `energy_mwh` | MWh | sold to the market; bought energy is negative (hourly rows, so MW = MWh) |
| `price_usd_mwh` | $/MWh | as published; can be negative |
| `amount_usd` | $ | cash received by the book: `amount_usd = energy_mwh * price_usd_mwh` on every line, so PnL is a plain sum |

CAISO settlement statements use the same quantity signs and the opposite dollar sign: on a
statement a negative amount is a payment to the scheduling coordinator (charge code 6013). A
loader for real statements flips the sign; the `amount_usd` column description says so.
Degradation is a non-cash line (`is_cash = false`). Every row carries `is_simulated = true`.

## Settlement arithmetic

Prices. `fct_prices_hourly` carries, per hour, the day-ahead LMP and the real-time price of the
trading book: the simple mean of the four fifteen-minute (FMM) LMPs of the hour from
`fct_fmm_prices_15min`, null unless all four intervals exist (`rt_price_status = missing`), and
`provisional` until the interval is `rt_final_after_days` (14) calendar days old. HASP and
five-minute (RTD) prices are not used anywhere. `dart_usd_mwh = da - rt`.

Trading (`int_trading__cleared_bids`, `int_ledger__trading`). Tariff section 11.3 and charge
code 6473: a virtual supply award is credited the day-ahead LMP and charged the simple average
of the four FMM LMPs of the trading hour; a virtual demand award is the mirror; charge code
6013 is the day-ahead leg.

```
cleared_mw  = null                 while the day-ahead price is unpublished
            = bid_mw               supply: da_lmp > limit (or no limit); demand: da_lmp < limit (or no limit)
            = 0                    otherwise
position_mw = +cleared_mw (supply) / -cleared_mw (demand)
award       : DA_ENERGY  energy =  position_mw  price = da_lmp_usd_mwh      price_status = first_fetch
liquidation : RT_FMM     energy = -position_mw  price = rt_fmm_lmp_usd_mwh  price_status = the FMM price's own
hour pnl    = position_mw * (da_lmp - rt_fmm)
```

The award is paid the cleared day-ahead price, never the bid price: the bid price only decides
whether the bid clears (uniform-price auction). An hour with fewer than four FMM intervals has a
null liquidation price and amount; it is never treated as zero.

Storage (`int_ledger__storage`). The committed schedule is treated as a day-ahead schedule
delivered exactly (tariff 11.2.1.1), so the FMM and RTD imbalance terms of 11.5 are zero and
the storage book has no real-time line. Charge and discharge are separate lines because the LP
can do both in one hour at deeply negative prices and degradation applies to discharge only:

```
discharge   : DA_ENERGY    energy =  discharge_mw  price = da_lmp_usd_mwh
charge      : DA_ENERGY    energy = -charge_mw     price = da_lmp_usd_mwh
degradation : DEGRADATION  energy =  discharge_mw  price = -degradation_usd_mwh   is_cash = false
day total   = sum(da * (d - c)) - deg * sum(d) = battery_sim.settle(c, d, da, deg)
```

Supply (`int_supply__delivered_hourly`, `int_ledger__supply`): `delivered_mw = potential_mw`
when the day-ahead price is at or above the strategy's offer floor (or the floor is null), else
0; one `DA_ENERGY / generation` line per delivering hour. Curtailment is perfect foresight
against the cleared day-ahead price, which is what an offer floor does in the day-ahead market.

### The tie rule

A virtual bid clears on a strict inequality: a limit equal to the clearing price does not clear
(the conservative reading for a paper position; in the real auction such a bid can clear
partially). The supply book delivers at `da_lmp_usd_mwh >= offer_floor_usd_mwh`: a zero-price
hour is delivered at zero revenue, since the floor means "do not sell below". The hours with a
day-ahead LMP of exactly zero are the only ones the two readings touch.

## The life of a position

Positions exist before prices do. A storage schedule and a set of bids for delivery day D are
committed before 10:00 Pacific on D-1; the day-ahead price of D is published that afternoon;
the fifteen-minute prices arrive through D and stay provisional for fourteen days.

```mermaid
flowchart LR
    P[position-day in the spine] --> N{every position hour priced?}
    N -- no --> PEND[pending: null dollars]
    N -- yes --> L{every ledger line settled?}
    L -- no --> PEND
    L -- yes --> V{any provisional price?}
    V -- yes --> PROV[provisional: dollars shown]
    V -- no --> SET[settled]
```

`int_pnl__position_days` is the spine: one row per operating date, book, strategy, asset and
forecast source on which a position exists, whether or not the day produced a ledger line.
Storage: every row of the dispatch control table, idle days included. Trading: every distinct
bid day of a strategy and source. Supply: every Pacific day on which a portfolio resource has a
priced hour for every hour of the day (the day-ahead cache's first and last Pacific days are
partial, and a part-day is never a settled supply day). `fct_pnl_daily` is the spine
left-joined to the ledger: a day on which the LP sat idle, no bid cleared or every daylight
hour was curtailed is a row with zero energy, zero dollars and `n_lines = 0`, which is what
keeps per-day figures honest (the perfect-foresight battery is idle on seven days of the price
history to date, five of them in 2025 and none in 2023 or 2024; the naive baselines on seven
each). Dollars are null, never a partial sum, while any line is unsettled or any position hour
lacks its price. On the morning of an issue the newest live issue is a pending position-day;
every evaluation window ends before it, so published figures do not move between a morning and an
evening state of the data.

The supply book counts the same hours everywhere. `int_supply__delivered_hourly` keeps only
Pacific days with a day-ahead price in every hour, so the cache's partial first day
(2023-03-31, seven priced hours: the history starts at UTC midnight) and, after an afternoon
fetch, its partial last day are positions nowhere: not in the supply ledger, not in the daily
table and not in `rpt_supply_resource_yearly` ([`simulator.md`](simulator.md)). Per resource, strategy and
calendar year the yearly report therefore equals the sum of the daily table's supply rows, and
`pnl__supply_yearly_equals_daily_pnl` holds the two marts to that identity on every build.
Partial years are flagged in the yearly report and never featured.

## Strategies and baselines

Fixed in the `strategies` seed, with the 1 MW size, the sensitivity grid and the baselines,
before any real-time price was joined to a forecast. No variant is added after the fact.

| strategy | book | role | rule |
|---|---|---|---|
| `band_fade_k100` | trading | strategy (book of record) | per hour with `p10 < p50 < p90`: virtual supply 1 MW offered at P90, virtual demand 1 MW bid at P10 |
| `band_fade_k050`, `band_fade_k000` | trading | sensitivity | supply at `p50 + k (p90 - p50)`, demand at `p50 - k (p50 - p10)` for k = 0.5 and 0; always reported next to the headline |
| `naive_band_fade` | trading | baseline | the same rule with k = 1 and the band taken from the empirical 10th and 90th percentile of the day-ahead price at the same Pacific clock hour over delivery days D-28 .. D-1 (at least 21 observations) |
| `always_supply` | trading | baseline | 1 MW of price-taking virtual supply every hour: the unconditional day-ahead/real-time premium |
| perfect foresight | trading | bound | `sum(abs(da - rt))` over the strategy's bid hours, computed in the summary, never a bid |
| `model_p50` | storage | strategy (book of record) | one LP per Pacific day on the forecast P50, settled at the actual day-ahead prices |
| `naive_recent` | storage | baseline (primary) | the same LP on the prices of the same clock hour on D-1 |
| `naive_weekly` | storage | baseline | the same LP on D-7 (the baseline `battery_sim.py run` prints) |
| `perfect_foresight` | storage | bound | the same LP on the actual prices |
| `curtail_negative` | supply | strategy (book of record) | deliver unless the day-ahead price is below 0 $/MWh |
| `must_run` | supply | baseline | deliver always |

Forecast sources are never blended: `live` positions come from issued files that are complete,
stamped at or before the deadline and issued at horizon 1 (`int_forecasts__issues.is_position_eligible`;
files without a stamp and files stamped after the deadline are excluded); `replay` positions
come from complete out-of-sample k=1 replay days; `none` means no forecast is involved.
Baseline bids start on the first Pacific day the committed FMM files cover completely, so no
baseline day is permanently pending for lack of a real-time price; baseline storage dispatch
settles on day-ahead prices alone and starts with the day-ahead history.

`naive_recent` is the primary storage baseline: yesterday's prices alone capture about 95% of
perfect foresight, because the daily price shape is stable and day-ahead-only arbitrage for a
four-hour battery is insensitive to forecast quality. A capture rate quoted without it would
mislead. The battery commits a self-schedule on a point forecast while a real resource submits
economic bids that the market optimises against cleared prices; "forecast value" here is the
difference between two self-schedules.

### The day-set rule

Each book's day set is defined once (`int_pnl__trading_days`, `int_pnl__storage_days`) and
read by its summary and its tests. Trading: the days of the window on which every compared
strategy (the window's forecast source plus the baselines) has a fully priced position-day: a
day-ahead price and four FMM intervals in every bid hour; the intersection, so a baseline with
a real-time gap on a book-of-record day drops that day for every strategy. Storage: on replay
and live windows the days on which `model_p50` of that source is fully settled; on history
windows the days on which every compared strategy is fully settled (the naive series lack a
few days after each DST change). So `n_days` is equal across the rows a reader compares, and a
baseline is never shown on its own longer history next to a forecast-driven row. Every summary
row carries `n_days`, `n_days_in_window`, `first_settled_date` and `last_settled_date`; the
trading summary also `n_days_provisional`, which a headline requires to be zero.

## Attribution of the trading book

With `a_h` the signed cleared MW of an hour, `x_h = da - rt` its spread and `B(h)` its hour
block (`dim_hour.hour_block`: night HE1-7, solar HE8-16, ramp HE17-21, eve HE22-24):

```
gross_pnl_usd     = sum(a_h * x_h)
mean_dart_usd_mwh = avg(x_h)                       over the strategy's bid hours in the window
block_mean(b)     = avg(x_h) over the bid hours with B(h) = b
premium_flat_usd  = sum(a_h) * mean_dart_usd_mwh   the exposure times the unconditional premium
premium_usd       = sum(a_h * block_mean(B(h)))    the exposure by hour block times that block's premium
hour_shape_usd    = premium_usd - premium_flat_usd what the position's hour pattern earns by itself
selection_usd     = gross_pnl_usd - premium_usd    the headline: what is left after the hour pattern is paid for
```

The premium is stratified by hour block because the book-of-record position is hour-shaped
(net supply by day, net demand by night) and the day-ahead/real-time spread has an hour-of-day
structure of its own; a flat premium would leave that structure inside "selection". The day is
the unit of inference: daily gross PnL (zero on a day with bids and no cleared hour) gives the
mean, standard deviation and t-statistic, and daily selection has its own. The headline is
`selection_usd` with its daily t-statistic, never gross PnL against zero. A day-ahead price
forecast is not a spread forecast, so the expected result is a null: the supply side carries
whatever PnL exists, most of it is the unconditional premium, and selection is not
distinguishable from zero on about 140 replay days and 16 live days. The summary reports it as
it comes.

### Fee scenarios

The `fee_scenarios` seed multiplies every trading summary row: `gross` (no costs) and
`fee_100`, a haircut of $1.00 per cleared MWh plus the $0.005 bid segment fee (tariff 11.22.5,
charged on every submitted bid, cleared or not). The haircut sits inside the range of uplift
allocated to virtual supply that the Department of Market Monitoring's 2024 annual report
implies (about $0.34 to $2.15 per MWh); it is an assumption and is labelled as one.

## Validation

| check | where |
|---|---|
| storage daily net PnL equals `battery_sim.settle` on the same schedule within $0.01, idle days included | `pnl__storage_ledger_matches_settle` |
| `battery_sim.run_sim` on the replay file reproduces the mart's daily `model_p50`, `perfect_foresight` and `naive_weekly` figures within $0.01; `battery_sim.summarize` on the control table reproduces every history window's `n_days`, $/MW-day and $/kW-year | `tests/warehouse/test_pnl_storage_reconciliation.py` |
| perfect foresight is a ceiling on every day | `pnl__perfect_foresight_is_a_ceiling` |
| a pandas settlement of the bids against the day-ahead cache and the FMM files reproduces every hourly award PnL within 1e-9 | `tests/warehouse/test_pnl_trading_reconciliation.py` |
| the attribution identity holds and `selection_usd` equals an independent per-hour recomputation from the awards | `pnl__trading_attribution_identity`, `pnl__trading_selection_recomputed_from_awards` |
| every strategy of a book has the book-of-record strategy's day set on replay and live windows | `pnl__day_sets_equal_across_strategies` |
| bids are issue-legal; live positions match the position-eligible issues in both directions; no position on an in-sample or partial replay day | `pnl__bids_are_issue_legal`, `pnl__live_positions_match_eligible_issues`, `pnl__no_position_on_in_sample_replay_days` |
| the daily table equals the ledger rolled up, every ledger day has a spine row, no partially settled day carries dollars, no fan-out on the DST days, `amount = energy * price` on every settled line | `pnl__daily_equals_ledger_rollup`, `pnl__ledger_days_have_spine_rows`, `pnl__unsettled_days_carry_no_dollars`, `pnl__no_fanout_on_dst_days`, `pnl__amount_equals_energy_times_price` |
| per resource, strategy and year, the supply yearly report equals the daily table's supply rows | `pnl__supply_yearly_equals_daily_pnl` |
| schedules depend on the decision prices alone: eight seeded days rebuilt from a forecast-only frame equal the full run | `tests/platform/facts/test_facts_dispatch.py` |
| the newest issue day is a pending position-day with null dollars on the morning state, excluded from every summary | `tests/warehouse/test_pnl_pending_day.py` |

The business rules themselves are dbt unit tests on hand-made rows: the strict clearing
inequality and the tie, the leg signs and the unsettled liquidation, charge, discharge and
degradation lines including an hour that does both, the idle and all-curtailed position-days,
and the daily roll-up on the 25-hour day.

## Not modelled

Grid management charges; uplift beyond the fee scenarios (IFM tier 1 and the reliability
capacity allocations); the flexible-ramp term on virtual awards; collateral and the virtual bid
reference price; price-correction make-whole; price impact (1 MW at a hub against thousands of
cleared virtual MW is small, and the assumption fails for size); ancillary services; resource
adequacy; real-time re-optimisation of the battery; nodal basis (every book settles at the hub,
so a physical resource's revenue at its own node is overstated or understated by an unknown
amount); the retail side of an energy supplier. The day-ahead price cache is a first fetch that
is never re-read, so a later price correction is not in the books. The 2026-05-01 market
redesign (EDAM and the day-ahead market enhancements) and the change of forecast vintage on
2026-07-06 sit inside the evaluation windows.

## Wording

Positions are "simulated paper positions, price-taker, 1 MW, hub-settled, before fees and
uplift". A forecast-driven window is never annualised and a trading figure is never scaled by
MW; `usd_per_kw_year` exists only for full calendar years of the storage baselines. No figure is
a counterfactual earning claim: it is what the rule settles to on the days it covers. The battery
commits a self-schedule on a point forecast while a real resource bids economically. The
published rows of both books, with their windows, baselines and caveats, are the storage and
trading sections of [`results.md`](results.md); what is not modelled is collected in
[`limitations.md`](limitations.md).
