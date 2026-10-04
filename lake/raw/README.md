# lake/raw: committed, platform-owned raw data

Files here are written only by `python -m caiso_platform ingest run`, never by the forecast loop
(the loop's state store is `data/`, `forecasts/`, `models/`). They are committed because they
cannot be regenerated offline, and in the case of real-time prices not at all once the data ages
out of OASIS (about 39 months of retention, rolling daily). Every write goes through the same
path: fetch into a staged copy, audit it, publish it atomically, so a file here has passed its
checks. Schemas: `caiso_platform/schemas.py` (`RAW`), which the fetchers, the ingest core and the
dbt sources all read.

| path | source | refresh |
|---|---|---|
| `fmm_lmp/<node>/<UTC year>.csv` | CAISO OASIS `PRC_RTPD_LMP` version 3, `market_run_id=RTPD` (fifteen-minute market LMP and its MCE, MCC, MCL and MGHG components, $/MWh as published) | `python -m caiso_platform ingest run --sources fmm_lmp --mode refetch` |
| `fmm_lmp/known_gaps.csv` | UTC days the file holds short after a retry (OASIS returned them short, or intervals were quarantined); `missing` mode does not request them again, and a refetch that completes a day removes its record | written by the same command |
| `resource_weather/solar.csv`, `wind.csv` | Open-Meteo archive API (`models=ecmwf_ifs`) and historical-forecast API (`models=gfs_hrrr`) | `python -m caiso_platform ingest run --sources resource_wx_solar resource_wx_wind` |
| `resource_weather/sites.csv` | the endpoint, model, grid cell and elevation each site's weather comes from | `python -m caiso_platform ingest run --sources resource_wx_sites` |

## Provenance

**Fifteen-minute prices.** Node `TH_SP15_GEN-APND`, from 2023-08-01 00:00 UTC, one file per
UTC year; the audit requires 96 intervals on every complete UTC day and `known_gaps.csv` lists
the days OASIS left short. The initial fill was fetched from OASIS on 2026-10-03 (UTC, the date of
its fetch stamps) in 25-day requests, newest year first, with a 5 s pause between requests; every
row carries `fetched_at_utc`, the stamp of the fetch that last wrote or confirmed it, which is the
price vintage the warehouse derives `price_status` from (`final` fourteen UTC days after the
interval's date, `provisional` before). A refresh rewrites the current year's file and moves the stamp on the rows it touched;
`git log -- lake/raw/fmm_lmp` is the audit trail of every refresh. Intervals whose components do
not close the identity `LMP = MCE + MCC + MCL + MGHG` (to 1e-4 at the published precision) are
never written here; they are quarantined under `lake/derived/` and the day stays a known gap
until a refetch fills it.

**Resource weather.** Hourly from 2023-04-01 00:00 UTC, `timezone=UTC`, `wind_speed_unit=ms`,
one request per site and calendar year, four SP15 sites from the `weather_sites` seed: solar at
`mojave` and `desert_center` (`shortwave_radiation`, `direct_normal_irradiance`,
`diffuse_radiation`, `temperature_2m`, `wind_speed_10m`; ECMWF IFS, the archive API), wind at
`tehachapi` and `san_gorgonio` (`wind_speed_80m`, `wind_speed_10m`, `temperature_2m`,
`surface_pressure`; HRRR, the historical-forecast API, the one model with a usable 80 m wind at
the California passes). The initial fill was fetched through the same fetchers the ingest runs
and committed on 2026-10-03 (UTC; the weather files carry no fetch stamp). Values are as
received: radiation is labelled at the end of its averaging hour and the simulator shifts it
(`docs/simulator.md`). Because `sites.csv` carries no stamp either, a refresh that finds nothing
new leaves it byte-identical.

Units and time conventions: `docs/architecture.md` and `docs/simulator.md`. How to refresh,
check and commit: `docs/operations.md`.

Weather data by [Open-Meteo.com](https://open-meteo.com/), licensed CC BY 4.0. Price data from
CAISO OASIS.
