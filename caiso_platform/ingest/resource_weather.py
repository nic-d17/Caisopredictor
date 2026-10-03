"""Open-Meteo weather for the simulated resources: the fetchers behind the platform sources
`resource_wx_solar`, `resource_wx_wind` and `resource_wx_sites`.

Two endpoints, each pinned to one model so that a refresh cannot silently change the physics:

- solar: the archive API, `models=ecmwf_ifs` (9 km reanalysis-like archive), with DNI and DHI
  fetched directly so that no decomposition model is needed;
- wind: the historical-forecast API, `models=gfs_hrrr` (3 km), variable `wind_speed_80m`. It is
  the only wind that is usable at the California passes: the global models used by the archive
  API give a capacity factor of 0.06 to 0.23 there, and `best_match` on this endpoint mixes
  models across heights (HRRR at 10 and 80 m, GFS at 100 and 120 m).

Values and time labels are stored as received (`timezone=UTC`, `wind_speed_unit=ms`): radiation
at stamp T is the mean over the preceding hour (T - 1 h, T]; temperature and wind are
instantaneous at T. The simulator applies the hour-label shift, not this module.

This module fetches and parses only. The committed files are written by `ingest_one`, which
upserts on the registry key; a frame returned here is already in registry column order and
sorted by that key, so writing it changes nothing but the rows that are new.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from datetime import date, timedelta

import numpy as np
import pandas as pd

from caiso_platform import schemas
from caiso_platform.seeds import read_seed

SOLAR_ENDPOINT = "https://archive-api.open-meteo.com/v1/archive"
WIND_ENDPOINT = "https://historical-forecast-api.open-meteo.com/v1/forecast"
SOLAR_MODEL = "ecmwf_ifs"
WIND_MODEL = "gfs_hrrr"

# What `sites.csv` records as the model behind each kind. A fallback for a period the pinned
# model does not cover would be annotated here (for example "ecmwf_ifs; best_match before
# 2024-01-01"); no such fallback is in use: both pinned models cover the whole history.
MODEL_LABEL = {"solar": SOLAR_MODEL, "wind": WIND_MODEL}

TIMEOUT_SECONDS = 120
PAUSE_SECONDS = 1.5  # between consecutive requests of one call (Open-Meteo asks for moderation)
BACKOFF_SECONDS = (5.0, 10.0, 15.0)  # four attempts, like the forecaster's Open-Meteo fetcher
TIMESTAMP_FORMAT = "%Y-%m-%d %H:%M:%S+00:00"
# The one day every site-and-kind snapshot requests: the grid cell, elevation and model in the
# response do not depend on the day, so the snapshot is byte-identical from one run to the next.
SITES_PROBE_DAY = date(2025, 6, 20)

KINDS: dict[str, dict[str, str]] = {
    "solar": {"source": "resource_wx_solar", "endpoint": SOLAR_ENDPOINT, "model": SOLAR_MODEL},
    "wind": {"source": "resource_wx_wind", "endpoint": WIND_ENDPOINT, "model": WIND_MODEL},
}


def _default_get() -> Callable:
    # The forecaster's session (one User-Agent, keep-alive), resolved at call time so that
    # importing this module does not import the forecaster.
    from caiso_platform import estimator_api as est

    return est.SESSION.get


def value_columns(kind: str) -> list[str]:
    """The weather variables of a kind, in registry (and request) order."""
    spec = schemas.RAW[KINDS[kind]["source"]]
    return [c for c in spec.columns if c not in spec.key]


def portfolio_sites(kind: str) -> list[tuple[str, float, float]]:
    """(site, latitude, longitude) of every site a `supply_resources` row of this technology
    uses, with coordinates from `weather_sites`; sorted by site name."""
    resources = read_seed("supply_resources")
    sites = read_seed("weather_sites").set_index("site")
    names = sorted(set(resources.loc[resources["technology"] == kind, "site"]))
    missing = [n for n in names if n not in sites.index]
    if missing:
        raise ValueError(f"supply_resources names sites absent from weather_sites: {missing}")
    return [(n, float(sites.at[n, "latitude"]), float(sites.at[n, "longitude"])) for n in names]


def _request(get: Callable, url: str, params: dict) -> dict:
    """One Open-Meteo request with the forecaster's retry pattern: four attempts, 5/10/15 s
    back-off, 120 s timeout. Returns the decoded JSON document."""
    last_err: Exception | None = None
    for attempt in range(len(BACKOFF_SECONDS) + 1):
        try:
            r = get(url, params=params, timeout=TIMEOUT_SECONDS)
            r.raise_for_status()
            return r.json()
        except Exception as e:  # noqa: BLE001 - transient 429/5xx during a backfill
            last_err = e
            if attempt < len(BACKOFF_SECONDS):
                time.sleep(BACKOFF_SECONDS[attempt])
    raise RuntimeError(f"Open-Meteo request failed after retries: {last_err}")


def _year_windows(start: date, end: date) -> list[tuple[date, date]]:
    """Inclusive (start_date, end_date) request windows, one per calendar year of [start, end)."""
    if end <= start:
        return []
    out = []
    a = start
    last = end - timedelta(days=1)
    while a <= last:
        b = min(date(a.year, 12, 31), last)
        out.append((a, b))
        a = b + timedelta(days=1)
    return out


def _parse_hourly(doc: dict, site: str, columns: list[str]) -> pd.DataFrame:
    """The `hourly` block of one response as a long frame: valid_time_utc (registry format),
    site, then the requested variables as float64, in registry order."""
    hourly = doc.get("hourly")
    if not hourly or "time" not in hourly:
        raise ValueError(f"Open-Meteo response for {site} has no hourly block: {doc}")
    missing = [c for c in columns if c not in hourly]
    if missing:
        raise ValueError(f"Open-Meteo response for {site} lacks {missing}")
    stamps = pd.to_datetime(hourly["time"], utc=True)
    # JSON null becomes NaN: a missing hour is a missing value, never a dropped row.
    frame = pd.DataFrame({c: np.asarray(hourly[c], dtype="float64") for c in columns})
    frame.insert(0, "site", site)
    frame.insert(0, "valid_time_utc", stamps.strftime(TIMESTAMP_FORMAT))
    return frame


def fetch_site_window(
    kind: str, site: str, lat: float, lon: float, start: date, end: date, *, get=None
) -> pd.DataFrame:
    """Hourly weather of one point for the UTC dates [start, end), one request per calendar
    year, in the registry layout of the kind's source. Stamps after the last hour that carries
    any value are dropped (the archive's not-yet-available tail), so a refresh asks for them
    again; a response with no value at all raises."""
    get = get or _default_get()
    spec = KINDS[kind]
    columns = value_columns(kind)
    frames = []
    for i, (a, b) in enumerate(_year_windows(start, end)):
        if i:
            time.sleep(PAUSE_SECONDS)
        params = {
            "latitude": f"{lat:.4f}",
            "longitude": f"{lon:.4f}",
            "hourly": ",".join(columns),
            "start_date": a.isoformat(),
            "end_date": b.isoformat(),
            "timezone": "UTC",
            "wind_speed_unit": "ms",
            "models": spec["model"],
        }
        frames.append(_parse_hourly(_request(get, spec["endpoint"], params), site, columns))
    if not frames:
        return pd.DataFrame(columns=list(schemas.RAW[spec["source"]].columns))
    out = pd.concat(frames, ignore_index=True)
    has_value = out[columns].notna().any(axis=1)
    if not has_value.any():
        raise ValueError(
            f"Open-Meteo returned no {kind} values for {site} over {start}..{end}: "
            f"model {spec['model']} does not cover the period"
        )
    return out.iloc[: int(has_value[has_value].index[-1]) + 1].reset_index(drop=True)


def _fetch_window(kind: str, start: date, end: date, *, get=None) -> pd.DataFrame:
    get = get or _default_get()
    source = KINDS[kind]["source"]
    spec = schemas.RAW[source]
    frames = []
    for i, (site, lat, lon) in enumerate(portfolio_sites(kind)):
        if i:
            time.sleep(PAUSE_SECONDS)
        frames.append(fetch_site_window(kind, site, lat, lon, start, end, get=get))
    out = pd.concat(frames, ignore_index=True) if frames else pd.DataFrame(columns=spec.columns)
    if not out.empty:
        # Every site ends at the same stamp: a site whose archive lags is trimmed to the
        # shortest, and the refresh asks for the missing hours of every site together.
        last_common = out.groupby("site")["valid_time_utc"].max().min()
        out = out[out["valid_time_utc"] <= last_common]
    return out.sort_values(list(spec.key))[list(spec.columns)].reset_index(drop=True)


def fetch_solar_window(start: date, end: date, *, get=None) -> pd.DataFrame:
    """Archive-API irradiance, temperature and 10 m wind for the UTC dates [start, end) at every
    portfolio solar site; columns and sort order of `schemas.RAW["resource_wx_solar"]`."""
    return _fetch_window("solar", start, end, get=get)


def fetch_wind_window(start: date, end: date, *, get=None) -> pd.DataFrame:
    """HRRR 80 m and 10 m wind, temperature and surface pressure for the UTC dates [start, end)
    at every portfolio wind site; columns and sort order of `schemas.RAW["resource_wx_wind"]`."""
    return _fetch_window("wind", start, end, get=get)


def probe_site(kind: str, site: str, lat: float, lon: float, *, get=None) -> dict:
    """One `sites` row for a point: the endpoint and model of the kind, and the grid cell and
    elevation the API reports for the point, read from a one-day request."""
    get = get or _default_get()
    params = {
        "latitude": f"{lat:.4f}",
        "longitude": f"{lon:.4f}",
        "hourly": value_columns(kind)[0],
        "start_date": SITES_PROBE_DAY.isoformat(),
        "end_date": SITES_PROBE_DAY.isoformat(),
        "timezone": "UTC",
        "wind_speed_unit": "ms",
        "models": KINDS[kind]["model"],
    }
    doc = _request(get, KINDS[kind]["endpoint"], params)
    return {
        "site": site,
        "kind": kind,
        "endpoint": KINDS[kind]["endpoint"],
        "model": MODEL_LABEL[kind],
        "requested_latitude": lat,
        "requested_longitude": lon,
        "grid_latitude": float(doc["latitude"]),
        "grid_longitude": float(doc["longitude"]),
        "grid_elevation_m": float(doc["elevation"]),
    }


def fetch_sites(*, get=None) -> pd.DataFrame:
    """One row per portfolio site and kind: the grid cell, elevation and model behind its
    weather, read from a one-day request to the kind's endpoint. No fetch stamp, so the frame
    is byte-identical from one run to the next while nothing changes."""
    get = get or _default_get()
    spec = schemas.RAW["resource_wx_sites"]
    rows = []
    for kind in sorted(KINDS):
        for site, lat, lon in portfolio_sites(kind):
            if rows:
                time.sleep(PAUSE_SECONDS)
            rows.append(probe_site(kind, site, lat, lon, get=get))
    out = pd.DataFrame(rows, columns=list(spec.columns))
    return out.sort_values(list(spec.key)).reset_index(drop=True)
