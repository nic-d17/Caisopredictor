# RESULTS — CAISO DAM SP15 estimator (as of 2026-07-05)

Numbers only. Every table lists the command that regenerates it.
All $/MWh. Holdout = last 90 days unless stated. Coverage target: nominal 80% (P10–P90 + conformal widening).

## Config

| | near bundle | far bundle |
|---|---|---|
| features | 39 (12 weather + 12 calendar + 6 price-lag + 2 fuel + 4 ISO + 3 outage) | 31 (12 weather + 12 calendar + 3 issue-price + horizon_days + 3 outage) |
| horizons served | D+1, D+2 (when sources published) | D+2..D+7 (fallback + far) |
| weather (train) | seam(lead 1/2), prevrun era 2024-02→; histfcst splice 2023-04→2024-01 | seam(lead k/k+1) per horizon k=2..7, prevrun era |
| weather (serve) | live forecast API (snapshot persisted per issue) | live forecast API |
| seam rule | target-day UTC hours ≤16:00 → lead k, later → lead k+1; k=7 evenings ride lead 7 (waiver). 16:00 UTC provisional — see HORIZON_AUDIT.md | same |
| price features | ≥24h-shifted lags/rolling stats (lag_1d..cong_share_7d) | issue-relative (lag_recent, roll7_iss, neg_share_30d_iss) |
| calibration | split-conformal: P10/P90 fit without last 90d of training; E = max(p10−y, y−p90); widen = 80th pct | same |
| recency weights | 0.5^(age_days/180) | same |
| leakage rule | every feature from data published before 10:00 PT on D−1 (bid deadline); enforced by `assert_day_ahead_safe` + `select_issue_vintage` tripwires | same, issue-relative |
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

## Horizon table (model vs same-PT-hour naive, OOS-90)

`python caiso_dam_estimator.py backtest`

| k | bundle | model MAE | model bias | coverage | naive MAE | naive bias | margin |
|---|---|---|---|---|---|---|---|
| 1 | near | 4.13 | +1.53 | 78% | 5.32 | −0.10 | +1.19 |
| 2 | far | 7.68 | +4.23 | 78% | 7.39 | −0.17 | −0.29 |
| 3 | far | 7.80 | +4.26 | 76% | 8.08 | −0.22 | +0.28 |
| 4 | far | 7.99 | +4.55 | 74% | 8.45 | −0.20 | +0.46 |
| 5 | far | 8.23 | +4.87 | 73% | 8.94 | +0.03 | +0.71 |
| 6 | far | 8.67 | +5.19 | 73% | 8.70 | +0.17 | +0.03 |
| 7 | far | 8.61 | +5.20 | 73% | 7.91 | +0.30 | −0.70 |

naive_k = same-PT-hour LMP of delivery day T−k (last day published at a 10:00 PT issue).
Verdict (per the <0.3 rule at k∈3..7): margins are below 0.3 at k=3 (+0.28), k=6 (+0.03) and negative at k=7 (−0.70; weekday-matched weekly persistence) — and k=2 is also negative (−0.29). The numbers support: **beyond D+2 the right product is the naive forecast plus a conformal band**; the far model also carries +4–5 bias where naive is near-unbiased. The near bundle (k=1) clears naive by +1.19.

## Scorecard to date (live-issued only)

`python caiso_dam_estimator.py evaluate --date <D>` (rows tagged with issuing model generation; re-issues route to forecasts/reissues.csv)

| date | MAE | bias | band hit |
|---|---|---|---|
| 2026-07-04 | 8.94 | −8.94 | 58% |
| 2026-07-05 | 2.54 | −1.86 | 100% |
| 2026-07-06 | 2.67 | −1.96 | 100% |

Pre-provenance annotations: 2026-07-04 was issued same-day (not day-ahead; model generation pre-lag-features). 2026-07-05/06 rows reflect the last pre-rule regeneration; generation tags begin 2026-07-05.

## Cross-generation re-issues (never in scorecard.csv)

`forecasts/reissues.csv` (populated by `evaluate` on post-deadline forecasts) + manual tracking pre-rule:

| date | model generation | MAE | band hit |
|---|---|---|---|
| 2026-07-06 | era5 + horizon-fix (live at issue) | 3.59 | 100% |
| 2026-07-06 | Stage B (seam weather, re-issue) | 3.01 | 100% |
| 2026-07-06 | Stage C (+outages, re-issue) | 2.67 | 100% |

## Plots

- `forecasts/replay_k1_TH_SP15_GEN-APND_2026-06-04.png` — best OOS day (MAE 2.00). `python caiso_dam_estimator.py replay --start 2026-06-01 --end 2026-07-04 --plot-date 2026-06-04`
- `forecasts/replay_k1_TH_SP15_GEN-APND_2026-07-04.png` — the 07-04 holiday miss. `... --plot-date 2026-07-04`
- `forecasts/horizon_curve.png` — model vs naive OOS MAE by horizon. `python caiso_dam_estimator.py backtest`
