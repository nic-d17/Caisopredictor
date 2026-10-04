> **Archived, 2026-10.** Kept for history. This page was written against older code and data
> (caches through 2026-07, the replay files that predate the per-hour walk-forward layer, and
> the previous weather pipeline); its numbers no longer reproduce from the repository. Current,
> regenerated results are in [`docs/results.md`](../results.md), every row from
> `marts.rpt_published_metrics` with its window and baseline. Superseded in particular: the
> horizon table (it reproduces only on caches truncated at 2026-07-11); the five-day scorecard
> (its first three days are untagged post-deadline files, not pre-deadline issues); the
> cross-generation re-issue rows that no file backs; "NEW 3.83 vs OLD 4.11" (part of its
> comparison window is in sample for the new bundle); the battery table's "+1.24 $/kW-yr,
> 46% of the gap" (stale replay inputs and the weaker weekly baseline; the primary baseline is now yesterday's
> prices); the bias-invariance corollary and the "+0.03 $/kW-yr" bundle exhibit (the per-hour
> recentering changes the hour shape); "best OOS day MAE 2.00" (an older layer's plot); the TB4
> trend figures; the "Gate status" paragraph (`backtest` judges its two fixed gates, recentered
> k=1 MAE within 0.05 of 4.13 and |bias| below 1, on the newest 120 delivery days, so their
> verdicts move with the data; the page records those of July 2026).

# RESULTS — CAISO DAM SP15 estimator (as of 2026-07-05)

Numbers only. Every table lists the command that regenerates it.
All $/MWh. Holdout = last 90 days unless stated. Coverage target: nominal 80% (P10–P90 + conformal widening).

## Config

| | near bundle | far bundle |
|---|---|---|
| features | 39 (12 weather + 12 calendar + 6 price-lag + 2 fuel + 4 ISO + 3 outage) | 31 (12 weather + 12 calendar + 3 issue-price + horizon_days + 3 outage) |
| horizons served | D+1 only (k=2 near was uncertified; fixed 2026-07-12) | D+2..D+7 (fallback + far) |
| weather (train) | seam(lead 1/2), prevrun era 2024-02→; histfcst splice 2023-04→2024-01 | seam(lead k/k+1) per horizon k=2..7, prevrun era |
| weather (serve) | live forecast API (snapshot persisted per issue) | live forecast API |
| seam rule | target-day UTC hours ≤16:00 → lead k, later → lead k+1; k=7 evenings ride lead 7 (waiver). 16:00 UTC provisional — see HORIZON_AUDIT.md | same |
| price features | ≥24h-shifted lags/rolling stats (lag_1d..cong_share_7d) | issue-relative (lag_recent, roll7_iss, neg_share_30d_iss) |
| calibration | split-conformal: P10/P90 fit without last 90d of training; E = max(p10−y, y−p90); widen = 80th pct | same |
| recency weights | 0.5^(age_days/180) | same |
| leakage rule | every feature from data published before 10:00 PT on D−1 (bid deadline); enforced by `assert_day_ahead_safe` + `select_issue_vintage` tripwires | same, issue-relative |
| issue-time layer | per-hour walk-forward recentering (28d per-hour mean, ≥14 obs/hour, scalar 14d/≥7 fallback) + per-block trailing conformal (30d, ≥14 days else bundle widen), live and in backtest/replay | same, per horizon |
| engine routing | k=1 near model; k=2..7 per `routing.json` (model-far at every k as of 2026-07-12) | |
| data | LMP/MCC + gas (SoCal Citygate FRSCE1/FRSDG1) + GHG + SLD_FCST 2DA + SLD_REN_FCST DAM + outage AM reports, all 2023-04→ (outages 1,189/1,192 days) | |

## Final ablation (seam weather, fresh conformal per row)

`python caiso_dam_estimator.py train --ablation`

| model | MAE | dMAE | RMSE | coverage | bias | verdict |
|---|---|---|---|---|---|---|
| lags-only | 6.09 | | 7.67 | 73% | +2.21 | |
| lags+weather | 4.89 | +1.20 | 6.30 | 84% | +1.71 | |
| +fuel/carbon | 4.72 | +0.17 | 6.03 | 80% | +1.92 | keep |
| +ISO forecasts | 4.48 | +0.24 | 5.50 | 81% | +1.31 | keep |
| full (+free) | 4.36 | +0.12 | 5.43 | 80% | +1.55 | keep |
| +outages | 4.16 | +0.20 | 5.26 | 78% | +1.54 | keep |

Permutation importance (full-model P50, ΔMAE when shuffled, top 8): net_load_fc +8.28, lag_1d +2.73, wind_fc +0.53, hour_cos +0.23, dow +0.14, gas_lag1 +0.11, solar_fc +0.08, outage_anom_30d +0.06.

## Fair comparison (seam inputs = serve vintage for both bundles)

`python caiso_dam_estimator.py compare`

| config | MAE | RMSE | bias | coverage |
|---|---|---|---|---|
| OLD era5-trained @ seam inputs | 4.11 | 5.16 | +1.25 | 77% |
| NEW fcst-trained @ seam inputs | 3.83 | 5.00 | +1.40 | 79% |
| OLD era5-trained @ ERA5 inputs (ref) | 4.19 | 5.25 | +1.38 | 73% |

Hindsight delta (old @ seam − old @ ERA5): **−0.08** MAE. Rationale note: both bundles are scored on seam inputs because that is what the near bundle trains on and what serve provides; the negative delta reflects that DAM prices clear on forecast information.

## Horizon table with per-hour walk-forward recentering (120 days, 2026-03-14 → 07-11)

`python caiso_dam_estimator.py backtest` (upgraded 2026-07-12)
Walk-forward layer, now per-PT-hour: c_h = trailing-28-day per-hour mean(P50−actual) where the hour has ≥14 obs, else the scalar 14-day mean (≥7 obs else 0); band w = per-hour-block (night HE1-7 / solar HE8-16 / ramp HE17-21 / eve HE22-24) trailing-30-day 80th-pct conformity, ≥14 days else bundle widen; strictly issue-legal (truncation proofs pass at every horizon). Motivation: the bias is hour-shaped and self-cancelling (solar −1.7, ramp +1.0, late eve +1.9 on the old OOS-90), so the old daily scalar corrected ~nothing of it. naive_recent = same-PT-hour LMP at T−k; naive_weekly = at T−7.

| k | bundle | before MAE | before bias | before cover | after MAE | after bias | after cover | nRec | nWk | margin vs best_naive |
|---|---|---|---|---|---|---|---|---|---|---|
| 1 | near | 4.15 | +1.45 | 79% | **3.89** | **+0.07** | 77% | 5.15 | 8.46 | +1.25 |
| 2 | far | 7.90 | +4.59 | 78% | 5.85 | +1.30 | 78% | 7.21 | 8.46 | +1.35 |
| 3 | far | 8.02 | +4.65 | 76% | 6.21 | +1.45 | 78% | 8.13 | 8.46 | +1.93 |
| 4 | far | 8.27 | +4.98 | 74% | 6.51 | +1.67 | 78% | 8.70 | 8.46 | +1.95 |
| 5 | far | 8.58 | +5.35 | 73% | 6.88 | +1.88 | 75% | 9.23 | 8.46 | +1.58 |
| 6 | far | 8.89 | +5.60 | 72% | 7.35 | +2.01 | 72% | 9.20 | 8.49 | +1.15 |
| 7 | far | 8.76 | +5.62 | 73% | 7.28 | +2.13 | 72% | 8.51 | 8.51 | +1.23 |

vs the scalar layer on the prior window: k=1 4.02 → 3.89, and far horizons gained 0.4–0.9 MAE each (k=2 6.71 → 5.85) because the far bundle's bias is also hour-shaped. Margins over best_naive now clear the 0.3 routing bar at every k. (Window moved a week vs the earlier table — 120 days through 07-11 — so before-columns differ slightly from the old print.)

## Per-horizon engine routing (pre-registered rule, applied mechanically)

`python caiso_dam_estimator.py backtest` → `routing.json`; `predict --engine auto` follows it.
Rule: for k∈2..7 ship the recentered model iff margin ≥ 0.3 over best_naive AND coverage ∈ [70, 95]; else the naive engine (naive_weekly P50 + walk-forward conformal band). k=1 always near.

| k | engine | reason |
|---|---|---|
| 1 | model-near | fixed by rule |
| 2 | model-far | margin +1.35, coverage 78% |
| 3 | model-far | margin +1.93, coverage 78% |
| 4 | model-far | margin +1.95, coverage 78% |
| 5 | model-far | margin +1.58, coverage 75% |
| 6 | model-far | margin +1.15, coverage 72% (was naive under the scalar layer) |
| 7 | model-far | margin +1.23, coverage 72% (was naive under the scalar layer) |

Live k=2 correctness fix (2026-07-12): predict previously let an afternoon k=2 run take the near bundle (uncertified — the backtest scores k=2 as far) and recentered it with k=1 error statistics (`k_eff = 1 if near`). Now the near bundle is gated to days_ahead ≤ 1 and `k_eff = days_ahead`, so live k=2 matches the certified configuration exactly. A dedicated k=2 bundle (2DA load forecast and day-I gas are issue-legal there) remains the obvious next upgrade.

Gate status, stated plainly: recentered k=1 MAE 3.89 **fails the literal "within 0.05 of 4.13" band in the improving direction** (−0.24); |bias| 0.07 < 1 passes; walk-forward and masking spot-checks pass at every horizon. The frozen-constant gate is now two improvements stale and should be replaced with a naive-margin + bundle-relative check.

## Scorecard to date (live-issued only)

`python caiso_dam_estimator.py evaluate --date <D>` (rows tagged with issuing model generation; re-issues route to forecasts/reissues.csv)

| date | MAE | bias | band hit |
|---|---|---|---|
| 2026-07-04 | 8.94 | −8.94 | 58% |
| 2026-07-05 | 2.54 | −1.86 | 100% |
| 2026-07-06 | 2.67 | −1.96 | 100% |
| 2026-07-07 | 4.40 | −4.16 | 100% |
| 2026-07-08 | 4.58 | −3.38 | 58% |

Post-deadline re-issues (scheduler misfires; in reissues.csv, not scorecard): 07-09 MAE 4.20 (71% band), 07-10 MAE 2.38 (100%). No forecast exists for 07-11/07-12 (missed fires). Across all six day-ahead-quality days 07-05..07-10: **MAE 3.46 | bias −2.76 | band 88%**.

The uniform negative bias (every live day under-forecast, vs +0.07 in backtest) was traced to a frozen walk-forward layer: `weather_prevrun.csv` was only extended by `fetch`, so serve-time recentering was computed from a trailing window ending 07-05 and never saw the live week. Fixed 2026-07-12 (`predict` now refreshes the prevrun cache and refuses a stale layer); with a fresh 60-day window the 07-13 issue shipped c=−0.12.

Pre-provenance annotations: 2026-07-04 was issued same-day (not day-ahead; model generation pre-lag-features). 2026-07-05/06 rows reflect the last pre-rule regeneration; generation tags begin 2026-07-05.

## Cross-generation re-issues (never in scorecard.csv)

`forecasts/reissues.csv` (populated by `evaluate` on post-deadline forecasts) + manual tracking pre-rule:

| date | model generation | MAE | band hit |
|---|---|---|---|
| 2026-07-06 | era5 + horizon-fix (live at issue) | 3.59 | 100% |
| 2026-07-06 | Stage B (seam weather, re-issue) | 3.01 | 100% |
| 2026-07-06 | Stage C (+outages, re-issue) | 2.67 | 100% |

## Battery arbitrage simulation (forecast value in dollars)

`python battery_sim.py run --replay-k1 forecasts/replay_k1_2026-03-01_2026-07-04.csv --replay-k3 forecasts/replay_k3_2026-03-01_2026-07-04.csv`

**Scope limitation (explicit): DA energy arbitrage only — no AS, no RT, no capacity revenue. A floor on real storage revenue and a clean measure of forecast value, not a full revenue model.**

Battery: 100 MW / 400 MWh, RTE 0.86, 1.0 cycle/day, $3/MWh discharge degradation, SoC0 50%, daily LP (HiGHS), terminal SoC = initial. Commit-then-settle: schedules committed on the forecast, settled on actuals; integrity proven by rebuilding 8 sampled days from forecast-only views (identical schedules).

k=1 OOS holdout, 90 days (headline; in-sample reported separately by the command, never blended):

| engine | $/MW-day | $/kW-yr |
|---|---|---|
| perfect foresight (ceiling) | 112 | 40.9 |
| model (recentered P50) | 108 | 39.4 |
| naive_weekly | 105 | 38.2 |

Capture rate (model/perfect): **96.4%**. Forecast value (model − naive), three framings of the same number: **+1.24 $/kW-yr** = **$124,234/yr on the simulated 100 MW unit** = **46.0% of the naive-to-perfect gap closed** ($740/day gap). Gates: perfect ≥ model on all 180 simulated days; model > naive on OOS total ($971,338 vs $940,705).

Horizon cost (same battery, committed on the D+3 forecast): 39.4 → **39.1 $/kW-yr** (capture 95.6%) — the D+1→D+3 horizon costs ~0.3 $/kW-yr.

Bias invariance (k=3 OOS, same days, same battery) — provable, confirmed empirically:

| | MAE | bias | model $/kW-yr |
|---|---|---|---|
| before recentering | 7.87 | +4.29 | 39.1 |
| after recentering | 7.02 | +1.11 | 39.1 |

The invariance is two lines of algebra, since c_k is constant within a delivery day. Shifting prices by −c changes any feasible schedule's objective by
`Σ(p−c)(d−ch) = Σp(d−ch) − c(Σd − Σch)`, and the terminal-SoC constraint forces `Σd = rte·Σch`, so
`Δobjective = +c(1−rte)·Σch` — a uniform per-MWh-charged hurdle shift of c(1−rte) ≈ 3.2 × 0.14 ≈ **0.45 $/MWh, against a ~50 $/MWh TB4 spread**. Schedules are near-invariant; the −$275 on $963k (−0.03%) is the empirical confirmation. Corollary: **recentering's battery value is ~0 at every k** — its value is calibration honesty (bias, coverage, MAE), while the +1.24 $/kW-yr of forecast value lives entirely in hour-shape quality.

Hour-shape isolation (one-off exhibit, `python exp_bundle_value.py`): old ERA5-trained vs current bundle, same LP, same 90 OOS days, both on the seam inputs they'd actually serve with, both under the identical walk-forward layer:

| bundle | MAE | revenue | $/kW-yr |
|---|---|---|---|
| old (era5-trained) | 4.09 | $970,529 | 39.36 |
| new (fcst-trained) | 4.02 | $971,300 | 39.39 |

The bundle upgrade is worth **+0.03 $/kW-yr (~$3.1k/yr on 100 MW)** in battery dollars — the walk-forward layer absorbs most of the old bundle's disadvantage, and generation-to-generation hour-shape differences are small. The economically meaningful shape gap is model-vs-naive, not between model generations.

Market context: mean TB4 spread 50.14 $/MWh (Apr 2023–Jul 2026), linear trend **−16.2 $/MWh per year** (`python battery_sim.py tb4` → forecasts/tb4_trend.png) — the spread-compression story.

## Plots

- `forecasts/replay_k1_TH_SP15_GEN-APND_2026-06-04.png` — best OOS day (MAE 2.00). `python caiso_dam_estimator.py replay --start 2026-06-01 --end 2026-07-04 --plot-date 2026-06-04`
- `forecasts/replay_k1_TH_SP15_GEN-APND_2026-07-04.png` — the 07-04 holiday miss. `... --plot-date 2026-07-04`
- `forecasts/horizon_curve.png` — model vs naive OOS MAE by horizon. `python caiso_dam_estimator.py backtest`
- `forecasts/dispatch_day.png` — committed dispatch vs price, median-revenue OOS day (charge in the negative midday trough, discharge on the morning shoulder and evening ramp). `python battery_sim.py run ...`
- `forecasts/tb4_trend.png` — monthly TB4 spread with trend. `python battery_sim.py tb4`
