"""Open-Meteo weather: the multi-site request with retries, the chunked extension of a cache, the
three cached archives (history, historical forecasts, previous runs) and the live forecast that
`predict` reads. `vintage.py`, apart from the network code, turns the previous-runs cache into the
weather an issue could have seen."""

from __future__ import annotations

import time
from datetime import date, timedelta
from pathlib import Path

import pandas as pd

from caiso_dam.config import HOURLY_VARS, PREVRUN_VARS, _all_sites
from caiso_dam.cache import _save_cache, _load_cache
from caiso_dam.session import SESSION


# ---------------------------------------------------------------------------
# Open-Meteo: historical (ERA5) and forecast weather
# ---------------------------------------------------------------------------

def _openmeteo_request(base_url: str, extra: dict, hourly_vars: list[str] | None = None) -> pd.DataFrame:
    sites = _all_sites()
    hourly_vars = HOURLY_VARS if hourly_vars is None else hourly_vars
    params = {
        "latitude": ",".join(f"{la:.4f}" for _, la, _ in sites),
        "longitude": ",".join(f"{lo:.4f}" for _, _, lo in sites),
        "hourly": ",".join(hourly_vars),
        "timezone": "UTC",
        "wind_speed_unit": "ms",
        **extra,
    }
    last_err: Exception | None = None
    for attempt in range(4):
        try:
            r = SESSION.get(base_url, params=params, timeout=120)
            r.raise_for_status()
            js = r.json()
            break
        except Exception as e:  # noqa: BLE001 - transient 429/5xx during multi-chunk backfills
            last_err = e
            if attempt < 3:
                time.sleep(5 * (attempt + 1))
    else:
        raise RuntimeError(f"Open-Meteo request failed after retries: {last_err}")
    if isinstance(js, dict):
        js = [js]
    frames = []
    for (name, _, _), blob in zip(sites, js):
        h = blob["hourly"]
        idx = pd.to_datetime(h["time"], utc=True)
        frames.append(pd.DataFrame({f"{v}__{name}": h[v] for v in hourly_vars}, index=idx))
    wx = pd.concat(frames, axis=1)
    return wx[~wx.index.duplicated(keep="last")].sort_index()


def _fetch_openmeteo_cached(
    cache: Path, base_url: str, hourly_vars: list[str], start: date, end: date,
    chunk_days: int, label: str,
) -> pd.DataFrame:
    """Chunked incremental Open-Meteo download, mirroring the OASIS cache pattern."""
    existing = _load_cache(cache)
    fetch_from = start
    if existing is not None and len(existing):
        fetch_from = (existing.index.max() + pd.Timedelta(hours=1)).date()
    if fetch_from >= end:
        print(f"[{label}] cache already covers through {existing.index.max():%Y-%m-%d %H:%M} UTC")
        return existing

    chunks = [] if existing is None else [existing]
    d = fetch_from
    while d < end:
        d2 = min(d + timedelta(days=chunk_days), end)
        print(f"[{label}] Open-Meteo {d} -> {d2}")
        chunks.append(_openmeteo_request(
            base_url,
            {"start_date": f"{d:%Y-%m-%d}", "end_date": f"{d2 - timedelta(days=1):%Y-%m-%d}"},
            hourly_vars,
        ))
        d = d2
        if d < end:
            time.sleep(1)

    wx = pd.concat(chunks).sort_index()
    wx = wx[~wx.index.duplicated(keep="last")]
    _save_cache(wx, cache)
    print(f"[{label}] cached {len(wx):,} hourly rows x {wx.shape[1]} columns -> {cache}")
    return wx


def fetch_weather_history(start: date, end: date, data_dir: Path) -> pd.DataFrame:
    """ERA5 reanalysis for [start, end), chunked by year, incrementally cached."""
    return _fetch_openmeteo_cached(
        data_dir / "weather_history.csv", "https://archive-api.open-meteo.com/v1/archive",
        HOURLY_VARS, start, end, 365, "wx",
    )


def fetch_weather_histfcst(start: date, end: date, data_dir: Path) -> pd.DataFrame:
    """Archived operational forecasts (~day-1 lead splice), all 5 vars to Apr 2023.

    Used only as the low-weight pre-Feb-2024 splice in the near training set;
    it is uniformly FRESHER than serve leads (0-24h vs 19-42h), so it must not
    dominate training or supply comparison holdout inputs.
    """
    return _fetch_openmeteo_cached(
        data_dir / "weather_histfcst.csv", "https://historical-forecast-api.open-meteo.com/v1/forecast",
        HOURLY_VARS, start, end, 365, "wxh",
    )


def fetch_weather_prevrun(start: date, end: date, data_dir: Path) -> pd.DataFrame:
    """Previous Runs archive: lead-specific vintages, all 5 vars x leads 1..7.

    One cache with lead-suffixed columns (385 series) - a single resume pointer
    keeps every lead's coverage aligned. 75-day chunks keep responses modest.
    """
    return _fetch_openmeteo_cached(
        data_dir / "weather_prevrun.csv", "https://previous-runs-api.open-meteo.com/v1/forecast",
        PREVRUN_VARS, start, end, 75, "wxp",
    )


def fetch_weather_forecast(forecast_days: int = 7, past_days: int = 2) -> pd.DataFrame:
    return _openmeteo_request(
        "https://api.open-meteo.com/v1/forecast",
        {"forecast_days": int(forecast_days), "past_days": int(past_days)},
    )
