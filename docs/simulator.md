# Hypothetical renewable resources

A hypothetical solar or wind plant is weather in, hourly megawatts out, settled at the SP15
hub by the same SQL as the rest of the warehouse. Python stops at megawatts; every dollar,
capacity factor and value factor is computed by dbt.

## Interface

A resource is configuration. The portfolio is the `supply_resources` seed
(`warehouse/seeds/supply_resources.csv`): add a row at a site of the `weather_sites` seed, run
`make warehouse`, read `marts.rpt_supply_resource_yearly`. A site whose weather is not yet under
`lake/raw/resource_weather/` needs the weather ingest of [`operations.md`](operations.md) first,
which requests every site a resource row names; without it the build stops with "no weather for
site". The four portfolio rows are 100 MWac single-axis-tracking PV
at Mojave and Desert Center and a 100 MW generic 80 m turbine fleet at Tehachapi and San
Gorgonio, all priced at `TH_SP15_GEN-APND`.

The command line is a thin front end over the same code and the same SQL:

```
python -m caiso_platform simulate --type solar --mw 100 --site mojave
    --type solar|wind  --mw F  (--site NAME | --lat F --lon F --name SLUG)
    [--start YYYY-MM-DD --end YYYY-MM-DD]      Pacific delivery dates, inclusive
    [--weather cached|fetch]                   cached = the committed files (default for named sites)
    solar: [--mount hsat|fixed] [--tilt 25 --azimuth 180] [--dc-ac 1.3] [--losses 0.14]
    wind:  [--hub-height 80] [--rated-speed 11.5] [--losses 0.15]
    [--no-settle]                              physics only: yearly MWh and capacity factor, no dbt
```

A named site reads the committed weather and works offline. An arbitrary point needs
`--weather fetch`: one Open-Meteo request per calendar year, cached under
`lake/derived/wx_cache/`; with `--weather cached` the command stops with a message. Without
`--no-settle` the scenario is written under `lake/derived/adhoc/<resource_id>/` (registry with
`origin = adhoc`, generation) and the supply reports are built into that directory's own DuckDB
file with `dbt build --select +rpt_supply_resource_yearly +rpt_supply_shape_validation --exclude
tag:portfolio_only --indirect-selection cautious --target-path <that directory>/target`. The
command prints the resource's rows of `rpt_supply_resource_yearly` (one per supply strategy and
year, partial years flagged) and of `rpt_supply_shape_validation` (full years only). The main
warehouse file is never opened, and an ad hoc resource never enters the books:
`int_ledger__supply` keeps portfolio resources only. Tests that only make sense for the
committed portfolio (registry completeness, the capacity-factor and value-factor bands, the
correlation tripwire) carry the tag `portfolio_only`, so a spring-only window with a negative
value factor settles without failing its own build.

The Python modules: `caiso_platform/sim/solar.py` and `wind.py` (pure numpy physics),
`sim/plant.py` (`SolarSpec`, `WindSpec`, `load_portfolio`, `load_resource_weather`,
`simulate_solar`, `simulate_wind`), `facts/generation.py` (the fact step that lands
`resource_generation.parquet` and `resource_registry.parquet`), `sim/cli.py` (the command) and
`ingest/resource_weather.py` (the Open-Meteo fetchers behind the `resource_wx_*` sources).

## Inputs and their models

| file | endpoint and model | variables | sites |
|---|---|---|---|
| `lake/raw/resource_weather/solar.csv` | archive API, `models=ecmwf_ifs` (9 km) | `shortwave_radiation`, `direct_normal_irradiance`, `diffuse_radiation` (W/m2), `temperature_2m` (degC), `wind_speed_10m` (m/s) | mojave, desert_center |
| `lake/raw/resource_weather/wind.csv` | historical-forecast API, `models=gfs_hrrr` (3 km) | `wind_speed_80m`, `wind_speed_10m` (m/s), `temperature_2m` (degC), `surface_pressure` (hPa) | tehachapi, san_gorgonio |
| `lake/raw/resource_weather/sites.csv` | both | the grid cell and elevation the API snapped each site to, and the model | all four |

Both files run hourly from 2023-04-01 00:00 UTC, with `timezone=UTC` and `wind_speed_unit=ms`,
one request per site and calendar year, and are refreshed by `python -m caiso_platform ingest
run --sources resource_wx_solar resource_wx_wind resource_wx_sites`. Site coordinates come from
the `weather_sites` seed. DNI and DHI are fetched directly, so no decomposition model is
needed. Wind is pinned to HRRR 80 m because it is the only usable wind at the California
passes: the global models behind the archive API give a capacity factor of 0.06 to 0.23 there,
and `best_match` on the historical-forecast API silently mixes HRRR (10 and 80 m) with GFS
(100 and 120 m). The simulator refuses a wind frame without `wind_speed_80m`.

The committed `data/weather_*.csv` caches of the price forecaster are not used: they carry five
variables at the forecaster's sites, no DNI or DHI, and their wind is global-model wind.

Weather data by [Open-Meteo.com](https://open-meteo.com/), licensed CC BY 4.0.

## Hour labels

Open-Meteo stamps radiation at the end of the hour it averages: the value at stamp T is the
mean over (T - 1 h, T]. The warehouse's `ts_utc` is the start of the interval, the day-ahead
price convention. The simulator therefore labels the output of radiation stamped T as
`ts_utc = T - 1 h` and evaluates the sun geometry at T - 30 min. With that shift the simulated
solar shape correlates about 0.98 with the SP15 fleet solar forecast; without it about 0.91,
and every solar hour is mispriced. A unit test pins the shift on a synthetic frame and the dbt
test `supply__solar_shape_correlation` (error below 0.95 on a full portfolio year) pins it on
the real data. Temperature, wind and pressure are instantaneous at the stamp, so the hour
beginning at t uses `0.5 * (x[t] + x[t + 1 h])`; an hour without both bounding stamps is not
simulated.

## Physics

Per unit of AC rating, hourly, vectorised numpy; PVWatts v5 (Dobos 2014, NREL/TP-6A20-62641)
unless stated. Against pvlib on a year of Open-Meteo irradiance the solar chain agrees to
0.03-0.07% of annual energy, so pvlib is not a dependency.

Solar:

- Sun position: Spencer's series (zenith within 0.6 deg of the SPA algorithm, 0.25 deg mean).
- Mount: a horizontal north-south single-axis tracker with backtracking (ground coverage ratio
  0.35, rotation limit 60 deg) by default; fixed tilt (`--mount fixed`, 25 deg south by
  default) as an option. The tracker geometry is computed from DNI and DHI; Open-Meteo's
  `global_tilted_irradiance` cannot represent a standard single-axis tracker.
- Plane-of-array irradiance: beam, Hay-Davies sky diffuse, isotropic ground reflection with
  albedo 0.2. Zero when the sun is below the horizon at mid-interval.
- Cell temperature: Faiman, `T_cell = T_air + POA / (25.0 + 6.84 * wind_10m)`.
- DC power: `P_dc0 * POA / 1000 * (1 + gamma * (T_cell - 25)) * (1 - losses)` with
  `P_dc0 = ac_mw * dc_ac_ratio`, gamma -0.0035 /degC (PVWatts "premium" module), losses 0.14
  (PVWatts: soiling, shading, mismatch, wiring, connections, light-induced degradation,
  nameplate, availability, combined).
- Inverter: PVWatts efficiency curve (nominal 0.96, reference 0.9637), clipped at the AC
  rating. DC/AC ratio 1.3 (NREL ATB 2024 utility-scale PV uses 1.34).

Wind:

- Hub-height speed: HRRR 80 m directly; a power-law shear with exponent 1/7 only when the hub
  height is not 80 m.
- Air density from surface pressure and temperature; the speed is normalised to standard
  density, `v * (rho / 1.225)^(1/3)` (IEC 61400-12-1), which costs about 8% of annual energy at
  Tehachapi's 1,285 m.
- Power curve: 0 below cut-in 3.0 m/s, cubic `(v^3 - v_in^3) / (v_r^3 - v_in^3)` to the rated
  speed 11.5 m/s, 1 to cut-out 25.0 m/s, 0 above. The rated speed is the exposed knob and no
  specific turbine is claimed: at Tehachapi 10.5 / 11.5 / 12.5 m/s give capacity factors of
  about 0.44 / 0.39 / 0.34.
- One multiplicative loss, 0.15 (wakes, electrical, availability), inside the 13-18% range
  NREL ATB 2024 states for land-based wind; an assumption, not a measurement.

Not modelled: incidence-angle and spectral losses, bifacial gain, horizon and row-to-row
diffuse shading, snow, degradation over time, wakes, direction effects, icing, high-wind
hysteresis. Using 10 m wind for module cooling overstates cooling a little.

## Settlement and the yearly report

`int_supply__delivered_hourly` joins the generation to `fct_dam_prices_hourly` on the hour (an
hour without a day-ahead price is not a position, and only Pacific days with a price in every
hour are positions: the price cache's partial first and last days are kept out, so the supply
ledger, the daily PnL table and the yearly report count the same hours) and crosses it with the
supply strategies of
the `strategies` seed: `curtail_negative` (offer floor 0 $/MWh, the book of record) and
`must_run` (no floor). Supply delivers at `price >= floor`, so a zero-price hour is delivered at
zero revenue; the trading book clears on a strict inequality. Curtailment is perfect foresight
against the cleared day-ahead price, which is what an offer floor does in the day-ahead market;
changing the floor needs no re-simulation. `int_ledger__supply` turns the delivered hours of
the portfolio resources into `DA_ENERGY` / `generation` lines of the unified ledger.

`rpt_supply_resource_yearly`, per resource, strategy and Pacific calendar year:

```
capacity_factor        = potential_mwh / (ac_mw * n_hours)
flat_price             = avg(da_lmp)                                 time-weighted, same hours
capture_price          = sum(potential_mw * da_lmp) / potential_mwh  the shape's price
value_factor           = capture_price / flat_price                  identical for both strategies
realized_price_usd_per_potential_mwh = revenue_usd / potential_mwh   per strategy
value_factor_realized  = realized_price / flat_price
capture_price_delivered_usd_mwh = revenue_usd / delivered_mwh        per delivered MWh, published as such
revenue_per_mw_year    = revenue_usd / ac_mw / n_hours * 8760
share_energy_in_negative_price_hours = sum(potential_mw where da_lmp < 0) / potential_mwh
is_full_year           = n_hours / hours_in_year >= 0.98
```

Value factor is a property of the shape, not of the strategy. Dividing curtail-and-deliver
revenue by delivered MWh while the negative hours stay in the flat price gives a flattering
number (about 0.8 for solar instead of 0.3-0.4); that per-delivered-MWh price is published
under its own name and never as a value factor. The term is `value_factor` throughout; "capture
rate" is reserved for model revenue over perfect-foresight revenue in the battery simulation.
Partial years are flagged and never featured: January to June alone gives a solar value factor
near 0.08, and must-run solar over March to May 2024 alone has a value factor of -1.4 on correct
data.

## Validation

`rpt_supply_shape_validation` compares every simulated resource with CAISO's SP15 day-ahead
solar or wind fleet forecast per full year: the hourly correlation over all hours, over the
hours in which the fleet forecast exceeds 1% of its yearly maximum, and over daily energy, plus
the simulated value factor next to the fleet shape's. It validates shape and timing, not
absolute energy: the fleet series is itself a forecast, of a growing fleet of mixed plants, so
a correlation below 1 is expected even for a perfect model. 2026 is excluded for wind, where the
fleet forecast level jumps for an unverified reason. Regenerate the table with:

```
make warehouse
python -m caiso_platform dbt -- show --inline "select resource_id, year, round(corr_with_fleet_forecast, 3) as corr_hourly, round(corr_daylight_hours, 3) as corr_daylight, round(corr_daily_energy, 3) as corr_daily, round(resource_value_factor, 3) as vf, round(fleet_value_factor, 3) as fleet_vf from {{ ref('rpt_supply_shape_validation') }} order by 1, 2" --limit 20
```

On the committed weather and prices (full years 2024 and 2025):

| resource | year | corr hourly | corr daylight | corr daily energy | value factor | fleet value factor |
|---|---|---|---|---|---|---|
| solar_desert_center_100mw | 2024 | 0.982 | 0.943 | 0.946 | 0.317 | 0.324 |
| solar_desert_center_100mw | 2025 | 0.984 | 0.950 | 0.959 | 0.403 | 0.405 |
| solar_mojave_100mw | 2024 | 0.978 | 0.933 | 0.963 | 0.337 | 0.324 |
| solar_mojave_100mw | 2025 | 0.976 | 0.928 | 0.944 | 0.422 | 0.405 |
| wind_san_gorgonio_100mw | 2024 | 0.717 | 0.714 | 0.773 | 0.886 | 0.915 |
| wind_san_gorgonio_100mw | 2025 | 0.727 | 0.725 | 0.792 | 0.987 | 0.939 |
| wind_tehachapi_100mw | 2024 | 0.868 | 0.866 | 0.906 | 0.973 | 0.915 |
| wind_tehachapi_100mw | 2025 | 0.837 | 0.835 | 0.882 | 0.952 | 0.939 |

Capacity factors on the same years (`rpt_supply_resource_yearly`, `must_run`): Mojave 0.334 and
0.335, Desert Center 0.331 and 0.327 (NREL ATB 2024 one-axis class 1 mean is 0.340 at DC/AC
1.34); Tehachapi 0.400 and 0.385, San Gorgonio 0.365 and 0.355. The simulated solar value factor
matches the fleet shape's within 0.02 in both years, a second, economic validation of the shape.
One HRRR point explains about 50-75% of the hourly variance of a 3.5 GW regional wind fleet and
most of its seasonal and diurnal shape; wind is materially less certain than solar.

The same rows, regenerated by `make report` on every build and compared by `make report-check`,
are the supply section of [`results.md`](results.md); `make warehouse` is the command behind the
table above.

The dbt tests behind this: unit tests pin the floor rule (price below, at and above the floor;
null floor) and the flat-block identity (a constant 1 MW block has value factor 1 and capture
price equal to the flat price); singular tests pin `delivered + curtailed = potential`,
`0 <= potential_mw <= ac_mw`, the value factor within [0, 1.5] on full portfolio years, every
seed row present in the registry, the solar correlation of at least 0.95 (error), and the
planning bands as warnings: solar single-axis at DC/AC 1.3 in [0.29, 0.36], wind in
[0.30, 0.45]. The bands come from 2025 runs; a legitimately low-wind year must warn, not fail,
and a band is never widened after seeing a result. Python-versus-SQL parity: a pandas
reference computed from the generation Parquet and the price cache reproduces revenue, value
factor and realized price within 1e-9 on both warehouse builds (`make test-warehouse`).

## Limits

- Hub price, not the plant's node. Desert solar nodes clear below the hub in solar hours, so hub
  pricing overstates solar revenue by an unmeasured basis.
- Day-ahead energy only: no real-time imbalance settlement, ancillary services, resource
  adequacy, RECs, PPA or tax credits, no scheduling fees or uplift.
- One weather grid point per plant (the spread between irradiance sources is about +/-5% of
  annual energy); a new plant is assumed not to move prices.
- Perfect-foresight curtailment against the cleared day-ahead price.
- Wind is materially less certain than solar: a generic power curve, one multiplicative loss,
  no wake, icing or hysteresis model; the weather model matters more than any of these.
- Solar: no incidence-angle, spectral, bifacial, shading or snow model.
- Simulated positions, not plants: nothing here was built, metered or settled.

How the delivered hours enter the books is in [`pnl.md`](pnl.md); the limits of every book,
in [`limitations.md`](limitations.md).
