# lake/raw: committed, platform-owned raw data

Files here are written only by `python -m caiso_platform ingest run`, never by the forecast loop
(the loop's state store is `data/`, `forecasts/`, `models/`). They are committed because they
cannot be regenerated offline, and in the case of real-time prices not at all once the data ages
out of OASIS (about 39 months of retention, rolling daily). Every write goes through the same
path: fetch into a staged copy, audit it, publish it atomically, so a file here has passed its
checks.

| path | source | refresh |
|---|---|---|
| `fmm_lmp/<node>/<UTC year>.csv` | CAISO OASIS `PRC_RTPD_LMP` v3 (fifteen-minute market LMP and components) | `python -m caiso_platform ingest run --sources fmm_lmp` |
| `fmm_lmp/known_gaps.csv` | UTC days the file holds short after a retry (OASIS returned them short, or intervals were quarantined); `missing` mode does not request them again, and a refetch that completes a day removes its record | written by the same command |
| `resource_weather/solar.csv`, `wind.csv` | Open-Meteo archive (`ecmwf_ifs`) and historical-forecast (`gfs_hrrr`) APIs | `python -m caiso_platform ingest run --sources resource_wx_solar resource_wx_wind` |
| `resource_weather/sites.csv` | the grid cell and model each site's weather comes from | `python -m caiso_platform ingest run --sources resource_wx_sites` |

Schemas: `caiso_platform/schemas.py` (`RAW`). Units and time conventions: `docs/architecture.md`
and `docs/simulator.md`. How to refresh and commit: `docs/operations.md`.

Weather data by Open-Meteo.com, licensed CC BY 4.0. Price data from CAISO OASIS.
