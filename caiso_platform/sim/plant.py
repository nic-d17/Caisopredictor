"""Plants: a resource specification plus the committed weather gives hourly potential MW.

Hour labels, the part most likely to be wrong. Open-Meteo stamps radiation at the END of the
hour it averages: the value at stamp T is the mean over (T - 1 h, T]. The repo's `ts_utc` is
the START of the interval, so simulated solar for stamp T is labelled `ts_utc = T - 1 h` and the
sun geometry is evaluated at the middle of that hour, T - 30 min. With the shift the simulated
shape correlates 0.98 with the SP15 fleet solar forecast; without it 0.91. Temperature and wind
are instantaneous at the stamp, so the hour beginning at t uses `0.5 * (x[t] + x[t + 1 h])`;
an hour without both bounding stamps is not simulated.

Output is megawatts only. Settlement, curtailment and every dollar live in the warehouse.
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np
import pandas as pd

from caiso_platform import schemas
from caiso_platform.ingest.resource_weather import KINDS
from caiso_platform.paths import BuildContext, default_context
from caiso_platform.seeds import read_seed
from caiso_platform.sim import solar, wind

# Recorded in the resource registry; bump when the physics or the hour-label rule changes, so a
# landed generation file says which simulator produced it.
SIM_VERSION = "1.0"

SOLAR_COLUMNS = (
    "shortwave_radiation",
    "direct_normal_irradiance",
    "diffuse_radiation",
    "temperature_2m",
    "wind_speed_10m",
)
WIND_COLUMNS = ("wind_speed_80m", "wind_speed_10m", "temperature_2m", "surface_pressure")
WIND_REFERENCE_HEIGHT_M = 80.0

GLOBAL_WIND_REFUSED = (
    "wind simulation needs HRRR 80 m wind (column wind_speed_80m from the historical-forecast "
    "API, lake/raw/resource_weather/wind.csv): global-model wind gives a capacity factor of "
    "0.06 to 0.23 at the California passes and is refused"
)


@dataclass(frozen=True)
class SolarSpec:
    resource_id: str
    site: str
    lat: float
    lon: float
    ac_mw: float
    mount: str = "hsat"  # "hsat" (horizontal single-axis tracker) or "fixed"
    tilt_deg: float = 25.0  # fixed mount only
    azimuth_deg: float = 180.0  # fixed mount only; clockwise from north
    dc_ac_ratio: float = 1.3
    loss_fraction: float = 0.14
    gamma_per_c: float = -0.0035
    gcr: float = 0.35
    max_angle_deg: float = 60.0
    albedo: float = 0.2


@dataclass(frozen=True)
class WindSpec:
    resource_id: str
    site: str
    lat: float
    lon: float
    ac_mw: float
    hub_height_m: float = 80.0
    cut_in_ms: float = 3.0
    rated_speed_ms: float = 11.5
    cut_out_ms: float = 25.0
    loss_fraction: float = 0.15
    shear_alpha: float = 1 / 7


def technology(spec: SolarSpec | WindSpec) -> str:
    return "solar" if isinstance(spec, SolarSpec) else "wind"


def _value(row: pd.Series, name: str, default):
    """A seed cell, or the spec default when the cell is empty."""
    v = row.get(name)
    return default if v is None or pd.isna(v) else v


def portfolio_table(ctx: BuildContext | None = None) -> pd.DataFrame:
    """The `supply_resources` seed joined to `weather_sites` for the coordinates: one row per
    portfolio resource, the configuration the fact step and the registry read."""
    resources = read_seed("supply_resources", ctx)
    sites = read_seed("weather_sites", ctx)[["site", "latitude", "longitude"]]
    joined = resources.merge(sites, on="site", how="left", validate="many_to_one")
    unknown = joined.loc[joined["latitude"].isna(), "site"].tolist()
    if unknown:
        raise ValueError(f"supply_resources names sites absent from weather_sites: {unknown}")
    return joined


def spec_from_row(row: pd.Series) -> SolarSpec | WindSpec:
    common = {
        "resource_id": str(row["resource_id"]),
        "site": str(row["site"]),
        "lat": float(row["latitude"]),
        "lon": float(row["longitude"]),
        "ac_mw": float(row["ac_mw"]),
    }
    if row["technology"] == "solar":
        return SolarSpec(
            **common,
            mount=str(_value(row, "mount", SolarSpec.mount)),
            tilt_deg=float(_value(row, "tilt_deg", SolarSpec.tilt_deg)),
            azimuth_deg=float(_value(row, "azimuth_deg", SolarSpec.azimuth_deg)),
            dc_ac_ratio=float(_value(row, "dc_ac_ratio", SolarSpec.dc_ac_ratio)),
            loss_fraction=float(_value(row, "loss_fraction", SolarSpec.loss_fraction)),
        )
    if row["technology"] == "wind":
        return WindSpec(
            **common,
            hub_height_m=float(_value(row, "hub_height_m", WindSpec.hub_height_m)),
            rated_speed_ms=float(_value(row, "rated_speed_ms", WindSpec.rated_speed_ms)),
            loss_fraction=float(_value(row, "loss_fraction", WindSpec.loss_fraction)),
        )
    raise ValueError(f"{row['resource_id']}: unknown technology {row['technology']!r}")


def load_portfolio(ctx: BuildContext | None = None) -> list[SolarSpec | WindSpec]:
    """Every `supply_resources` row as a spec, with coordinates from `weather_sites`."""
    table = portfolio_table(ctx)
    return [spec_from_row(row) for _, row in table.iterrows()]


def weather_frame(long: pd.DataFrame, site: str) -> pd.DataFrame:
    """One site's rows of a long weather file as a frame indexed by `valid_time_utc` (UTC),
    sorted, duplicates dropped, values as float."""
    rows = long[long["site"] == site]
    if rows.empty:
        present = sorted(long["site"].astype(str).unique())
        raise ValueError(f"no weather for site {site!r}; sites present: {present}")
    index = pd.DatetimeIndex(
        pd.to_datetime(rows["valid_time_utc"], utc=True), name="valid_time_utc"
    )
    out = rows.drop(columns=["valid_time_utc", "site"]).set_index(index).astype(float)
    return out[~out.index.duplicated(keep="last")].sort_index()


def load_resource_weather(kind: str, site: str, ctx: BuildContext | None = None) -> pd.DataFrame:
    """The committed Open-Meteo weather of one portfolio site: `lake/raw/resource_weather/
    solar.csv` for kind "solar", `wind.csv` for kind "wind". Index `valid_time_utc` (UTC) with
    the Open-Meteo stamps as received; the hour-label shift is applied by `simulate_solar`."""
    ctx = ctx or default_context()
    if kind not in KINDS:
        raise ValueError(f"kind must be one of {sorted(KINDS)}, not {kind!r}")
    path = schemas.raw_path(KINDS[kind]["source"], ctx.lake_raw_dir, ctx.node)
    if not path.exists():
        raise FileNotFoundError(f"no committed {kind} weather at {path}")
    return weather_frame(pd.read_csv(path, dtype={"site": str}), site)


def _utc_index(wx: pd.DataFrame) -> pd.DatetimeIndex:
    """The frame's stamps as a UTC DatetimeIndex; a naive index is taken to be UTC already."""
    index = pd.DatetimeIndex(wx.index)
    return index.tz_localize("UTC") if index.tz is None else index.tz_convert("UTC")


def _mean_with_next(x: pd.Series, at: pd.DatetimeIndex) -> np.ndarray:
    """`0.5 * (x[t] + x[t + 1 h])` for the hour beginning at each instant of `at`; NaN when
    either stamp is absent."""
    return 0.5 * (
        x.reindex(at).to_numpy(dtype=float) + x.reindex(at + pd.Timedelta(hours=1)).to_numpy(float)
    )


def _finite_rows(*arrays) -> np.ndarray:
    ok = np.ones(len(arrays[0]), dtype=bool)
    for a in arrays:
        ok &= np.isfinite(a)
    return ok


def simulate_solar(spec: SolarSpec, wx: pd.DataFrame) -> pd.Series:
    """Hourly potential MW of a PV plant from Open-Meteo irradiance (`shortwave_radiation`,
    `direct_normal_irradiance`, `diffuse_radiation`), `temperature_2m` and `wind_speed_10m`
    indexed by the Open-Meteo stamp. Returns `potential_mw` indexed by `ts_utc` = hour
    beginning = stamp - 1 h; hours with a missing input are left out."""
    missing = [c for c in SOLAR_COLUMNS if c not in wx.columns]
    if missing:
        raise ValueError(f"{spec.resource_id}: solar weather lacks {missing}")
    stamps = _utc_index(wx)
    wx = wx.set_axis(stamps)
    ts_utc = stamps - pd.Timedelta(hours=1)
    zenith, azimuth, e0 = solar.solar_position(
        stamps - pd.Timedelta(minutes=30), spec.lat, spec.lon
    )
    ghi = wx["shortwave_radiation"].to_numpy(dtype=float)
    dni = wx["direct_normal_irradiance"].to_numpy(dtype=float)
    dhi = wx["diffuse_radiation"].to_numpy(dtype=float)
    temp = _mean_with_next(wx["temperature_2m"], ts_utc)
    wind_10m = _mean_with_next(wx["wind_speed_10m"], ts_utc)
    if spec.mount == "hsat":
        tilt, surface_azimuth = solar.tracker_orientation(
            zenith, azimuth, max_angle_deg=spec.max_angle_deg, gcr=spec.gcr, backtrack=True
        )
    elif spec.mount == "fixed":
        tilt = np.full(len(stamps), spec.tilt_deg)
        surface_azimuth = np.full(len(stamps), spec.azimuth_deg)
    else:
        raise ValueError(f"{spec.resource_id}: mount must be 'hsat' or 'fixed', not {spec.mount!r}")
    poa = solar.poa_irradiance(
        dni, dhi, ghi, zenith, azimuth, tilt, surface_azimuth, e0, albedo=spec.albedo
    )
    per_unit = solar.pv_ac_per_unit(
        poa,
        temp,
        wind_10m,
        dc_ac_ratio=spec.dc_ac_ratio,
        gamma_per_c=spec.gamma_per_c,
        loss_fraction=spec.loss_fraction,
    )
    ok = _finite_rows(ghi, dni, dhi, temp, wind_10m)
    out = pd.Series(np.where(ok, spec.ac_mw * per_unit, np.nan), index=ts_utc, name="potential_mw")
    out.index.name = "ts_utc"
    return out.dropna().sort_index()


def simulate_wind(spec: WindSpec, wx: pd.DataFrame) -> pd.Series:
    """Hourly potential MW of a wind plant from HRRR `wind_speed_80m`, `temperature_2m` and
    `surface_pressure` indexed by the Open-Meteo stamp. The hour beginning at t uses the mean
    of the stamps t and t + 1 h (all three are instantaneous), the density from pressure and
    temperature, and the power-law shear only when the hub height is not 80 m. Returns
    `potential_mw` indexed by `ts_utc` = hour beginning. A frame without `wind_speed_80m`
    (archive or best-match wind) is refused."""
    if "wind_speed_80m" not in wx.columns:
        raise ValueError(f"{spec.resource_id}: {GLOBAL_WIND_REFUSED}")
    missing = [c for c in ("temperature_2m", "surface_pressure") if c not in wx.columns]
    if missing:
        raise ValueError(f"{spec.resource_id}: wind weather lacks {missing}")
    ts_utc = _utc_index(wx)
    wx = wx.set_axis(ts_utc)
    v80 = _mean_with_next(wx["wind_speed_80m"], ts_utc)
    temp = _mean_with_next(wx["temperature_2m"], ts_utc)
    pressure = _mean_with_next(wx["surface_pressure"], ts_utc)
    v_hub = v80
    if spec.hub_height_m != WIND_REFERENCE_HEIGHT_M:
        v_hub = wind.shear_to_height(
            v80, WIND_REFERENCE_HEIGHT_M, spec.hub_height_m, spec.shear_alpha
        )
    per_unit = wind.wind_ac_per_unit(
        v_hub,
        wind.air_density(temp, pressure),
        loss_fraction=spec.loss_fraction,
        cut_in=spec.cut_in_ms,
        rated=spec.rated_speed_ms,
        cut_out=spec.cut_out_ms,
    )
    ok = _finite_rows(v80, temp, pressure)
    out = pd.Series(np.where(ok, spec.ac_mw * per_unit, np.nan), index=ts_utc, name="potential_mw")
    out.index.name = "ts_utc"
    return out.dropna().sort_index()


def simulate(spec: SolarSpec | WindSpec, wx: pd.DataFrame) -> pd.Series:
    return simulate_solar(spec, wx) if isinstance(spec, SolarSpec) else simulate_wind(spec, wx)
