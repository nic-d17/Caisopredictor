"""Resource weather fetchers (Open-Meteo), registered as the platform sources resource_wx_solar,
resource_wx_wind and resource_wx_sites. Interface frozen; bodies follow."""

from __future__ import annotations

from datetime import date

import pandas as pd


def fetch_solar_window(start: date, end: date, *, get=None) -> pd.DataFrame:
    raise NotImplementedError("resource weather ingest is not implemented yet")


def fetch_wind_window(start: date, end: date, *, get=None) -> pd.DataFrame:
    raise NotImplementedError("resource weather ingest is not implemented yet")


def fetch_sites(*, get=None) -> pd.DataFrame:
    """One row per portfolio site and kind: the grid cell and model behind its weather."""
    raise NotImplementedError("resource weather ingest is not implemented yet")
