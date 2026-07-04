# CAISO DAM Price Estimator (weather-driven)

Estimates hourly CAISO day-ahead market (DAM) LMPs at a trading hub from weather forecasts. Outputs a P10/P50/P90 price curve for any date within the ~16 day weather horizon, as a table, CSV, and chart.

## Why weather

Weather drives both sides of CAISO net load. Temperature sets AC demand, irradiance sets solar output (the duck curve belly), and wind speed sets wind output. Net load determines where the system lands on the supply stack, which sets the price. This model learns the mapping from weather plus calendar features directly to the hub LMP, and uses quantile models because DAM prices are right-skewed and spiky, so a point estimate alone hides most of the risk.

## Quickstart

```bash
pip install -r requirements.txt

python caiso_dam_estimator.py selftest                  # validates env, no network
python caiso_dam_estimator.py fetch --start 2023-01-01  # ~5 min, one-time (cached)
python caiso_dam_estimator.py train
python caiso_dam_estimator.py predict                   # tomorrow, LA time
python caiso_dam_estimator.py predict --date 2026-07-08
```

Default hub is SP15 (`TH_SP15_GEN-APND`). Switch with `--node TH_NP15_GEN-APND`, `--node TH_ZP26_GEN-APND`, or a DLAP like `DLAP_SCE-APND`. Fetch and train once per node.

## Data sources (free, no keys)

- CAISO OASIS `SingleZip` API, report `PRC_LMP`, `market_run_id=DAM`, `version=12`, CSV via `resultformat=6`. Requests are chunked to 25 days (OASIS caps LMP pulls at 31) with a 5 second pause between calls per their usage policy, and everything is cached to `data/` so refreshes only pull the gap.
- Open-Meteo ERA5 archive for training weather (trails realtime by about a week) and the Open-Meteo forecast API for prediction. One multi-location request covers 11 sites: 5 load-weighted cities (LA, San Diego, San Jose, Sacramento, Fresno), 3 wind regions (Tehachapi, Altamont, San Gorgonio), 3 solar regions (Mojave, Desert Center, Westlands).

## Features

Load side: population-weighted temperature, humidity, cloud cover, hourly cooling and heating degrees, daily max temp and prior-day max (heat storage in buildings drives evening ramps during heat events), 24h lagged temp. Supply side: mean irradiance over the solar regions, city-weighted irradiance (behind-the-meter solar), wind speed and a cubic power-curve proxy capped at rated speed. Calendar: hour, day of week, month, weekend, CA holidays, and cyclical encodings. All joins are done in UTC and converted to Pacific only for day selection and display, so DST is handled correctly.

## Model and evaluation

Three `HistGradientBoostingRegressor` models with pinball loss at the 0.1, 0.5, and 0.9 quantiles. Training holds out the last 90 days and reports P50 MAE and RMSE, empirical P10-P90 coverage, and MAE of a same-hour-last-week persistence baseline so you can see whether the model actually beats naive. Expect roughly $5-12/MWh hourly MAE in normal regimes; nobody nails scarcity spikes with weather alone.

A natural daily eval loop: DAM prices for tomorrow publish around 1pm PT today, so you can run `predict` in the morning, then compare against the actual print in the afternoon. That slots directly into a virtual bidding harness (your forecast vs DA award is exactly the INC/DEC signal, though the true PnL comparison is DA vs RT).

## Known gaps and next steps

1. Gas prices. The biggest omitted fundamental. Heat rate times gas price sets the marginal cost level, so regime shifts (winter 2022-23 SoCal Citygate blowout) will show up as bias. Add daily fuel prices via OASIS `PRC_FUEL` or EIA and the model gets meaningfully better.
2. Train/serve weather mismatch. Training uses ERA5 reanalysis (actual weather) but prediction uses GFS/ECMWF forecasts. The cleaner setup trains on Open-Meteo's Historical Forecast API (archived model runs) so the model sees forecast-flavored inputs in both phases.
3. Supply-side state: generator and transmission outages (CAISO publishes these), hydro conditions, import availability. These drive the spikes weather cannot see.
4. Structure: per-hour models or a two-stage net-load-then-price model often beat one pooled model; a spike classifier layered on top helps the tails.
5. `gridstatus` (pip) is a solid fallback client if OASIS gets fussy, and adds RT prices for DA/RT spread work.

## Files

- `caiso_dam_estimator.py` - everything: fetch, features, train, predict, selftest
- `data/` - cached LMP and weather history (created on first fetch)
- `models/` - trained model bundles (joblib)
- `forecasts/` - prediction CSVs and charts
