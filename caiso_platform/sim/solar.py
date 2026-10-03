"""Photovoltaic physics, per unit of AC rating, vectorised numpy.

The chain is PVWatts v5 (Dobos 2014, NREL/TP-6A20-62641) with a few substitutions that keep the
module dependency-free: Spencer's series for the sun position, a horizontal north-south
single-axis tracker with backtracking, Hay-Davies sky diffuse and the Faiman cell-temperature
model. On a year of Open-Meteo irradiance the chain reproduces pvlib (SPA, `singleaxis`,
`get_total_irradiance`, `faiman`, `pvwatts_dc`, `pvwatts` inverter) to 0.03-0.07% of annual
energy.

Not modelled: incidence-angle (module cover) and spectral losses, bifacial gain, horizon and
row-to-row diffuse shading, snow, degradation over time. PVWatts applies the cover loss on top
of its 14% system losses, so this chain is slightly optimistic there; Perez diffuse would run
1-1.3% the other way.

Angles are degrees. Azimuth is clockwise from north (north 0, east 90, south 180, west 270).
Every function accepts and returns numpy arrays of one shape; none reads the clock or a file.
"""

from __future__ import annotations

import numpy as np

SOLAR_CONSTANT_WM2 = 1361.0
MIN_COS_ZENITH = 0.01745  # cos(89 deg): the floor pvlib applies to the Hay-Davies beam ratio
FAIMAN_U0 = 25.0  # W/m2/K, pvlib default (Faiman 2008)
FAIMAN_U1 = 6.84  # W/m3/s/K
INVERTER_REFERENCE_EFFICIENCY = 0.9637  # PVWatts v5 eq. 10


def _utc_day_and_hour(ts_utc) -> tuple[np.ndarray, np.ndarray]:
    """Day of year (1..366) and fractional UTC hour of each instant. Accepts a numpy datetime64
    array or a pandas DatetimeIndex (tz-aware ones are converted to UTC first)."""
    if hasattr(ts_utc, "tz") and ts_utc.tz is not None:
        ts_utc = ts_utc.tz_convert("UTC").tz_localize(None)
    t = np.asarray(ts_utc, dtype="datetime64[s]")
    day = t.astype("datetime64[D]")
    doy = (day - day.astype("datetime64[Y]")).astype("timedelta64[D]").astype(float) + 1.0
    hour = (t - day).astype("timedelta64[s]").astype(float) / 3600.0
    return doy, hour


def solar_position(ts_utc, lat: float, lon: float) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Sun position at the given UTC instants from Spencer's (1971) series.

    Returns (zenith_deg, azimuth_deg, e0_wm2): the apparent zenith without refraction, the
    azimuth clockwise from north, and the extraterrestrial normal irradiance corrected for the
    Earth-Sun distance. Against pvlib's SPA over a year of daylight hours at 34-36 N the zenith
    error is 0.25 deg mean, 0.55 max; the azimuth error 0.3 deg mean.
    """
    doy, hour = _utc_day_and_hour(ts_utc)
    g = 2.0 * np.pi / 365.0 * (doy - 1.0 + (hour - 12.0) / 24.0)
    eot_min = 229.18 * (
        0.000075
        + 0.001868 * np.cos(g)
        - 0.032077 * np.sin(g)
        - 0.014615 * np.cos(2 * g)
        - 0.040849 * np.sin(2 * g)
    )
    decl = (
        0.006918
        - 0.399912 * np.cos(g)
        + 0.070257 * np.sin(g)
        - 0.006758 * np.cos(2 * g)
        + 0.000907 * np.sin(2 * g)
        - 0.002697 * np.cos(3 * g)
        + 0.00148 * np.sin(3 * g)
    )
    true_solar_min = hour * 60.0 + eot_min + 4.0 * lon
    ha = np.radians(true_solar_min / 4.0 - 180.0)
    la = np.radians(lat)
    cos_zen = np.sin(la) * np.sin(decl) + np.cos(la) * np.cos(decl) * np.cos(ha)
    zenith = np.degrees(np.arccos(np.clip(cos_zen, -1.0, 1.0)))
    azimuth = (
        np.degrees(np.arctan2(np.sin(ha), np.cos(ha) * np.sin(la) - np.tan(decl) * np.cos(la)))
        + 180.0
    ) % 360.0
    e0 = SOLAR_CONSTANT_WM2 * (
        1.00011
        + 0.034221 * np.cos(g)
        + 0.00128 * np.sin(g)
        + 0.000719 * np.cos(2 * g)
        + 0.000077 * np.sin(2 * g)
    )
    return zenith, azimuth, e0


def tracker_orientation(
    zenith_deg, azimuth_deg, max_angle_deg: float = 60.0, gcr: float = 0.35, backtrack: bool = True
) -> tuple[np.ndarray, np.ndarray]:
    """Surface tilt and azimuth of a horizontal north-south single-axis tracker.

    The ideal rotation minimises the angle of incidence (negative = facing east, positive =
    facing west); with `backtrack` the rows rotate back towards flat while they would shade each
    other (Lorenzo et al. 2011, the rule pvlib's `singleaxis` applies), which needs the ground
    coverage ratio `gcr`; the rotation is then limited to +/- `max_angle_deg`. Defaults are a
    utility-scale tracker (GCR 0.35, 60 deg); PVWatts v5 itself assumes GCR 0.4 and 45 deg.
    Returns (tilt_deg, surface_azimuth_deg) with the surface azimuth 90 (east) or 270 (west);
    at night the tracker is flat.
    """
    zen = np.radians(np.asarray(zenith_deg, dtype=float))
    rel = np.radians(np.asarray(azimuth_deg, dtype=float) - 180.0)
    rotation = np.degrees(np.arctan2(np.sin(zen) * np.sin(rel), np.cos(zen)))
    rotation = np.where(zenith_deg < 90.0, rotation, 0.0)
    if backtrack:
        shading = np.abs(np.cos(np.radians(rotation))) / gcr
        with np.errstate(invalid="ignore"):
            correction = np.degrees(np.arccos(np.clip(shading, -1.0, 1.0)))
        rotation = np.where(shading < 1.0, rotation - np.sign(rotation) * correction, rotation)
    rotation = np.clip(rotation, -max_angle_deg, max_angle_deg)
    return np.abs(rotation), np.where(rotation >= 0.0, 270.0, 90.0)


def poa_irradiance(
    dni, dhi, ghi, zenith_deg, azimuth_deg, tilt_deg, surface_azimuth_deg, e0, albedo: float = 0.2
) -> np.ndarray:
    """Plane-of-array irradiance, W/m2: beam, Hay-Davies sky diffuse (circumsolar share equal to
    the anisotropy index DNI / E0, the rest isotropic) and isotropic ground reflection with the
    PVWatts default albedo 0.2. Zero wherever the sun is below the horizon (zenith >= 90): an
    hour whose mid-interval sun is down is night, whatever its averaged GHI says."""
    zen = np.radians(np.asarray(zenith_deg, dtype=float))
    tilt = np.radians(np.asarray(tilt_deg, dtype=float))
    dni, dhi, ghi = (np.asarray(x, dtype=float) for x in (dni, dhi, ghi))
    e0 = np.asarray(e0, dtype=float)
    cos_aoi = np.cos(zen) * np.cos(tilt) + np.sin(zen) * np.sin(tilt) * np.cos(
        np.radians(np.asarray(azimuth_deg, dtype=float) - np.asarray(surface_azimuth_deg, float))
    )
    cos_aoi = np.clip(cos_aoi, 0.0, None)
    cos_zen = np.clip(np.cos(zen), 0.0, None)
    beam = dni * cos_aoi
    anisotropy = np.clip(dni / e0, 0.0, 1.0)
    beam_ratio = cos_aoi / np.maximum(cos_zen, MIN_COS_ZENITH)
    sky = dhi * (anisotropy * beam_ratio + (1.0 - anisotropy) * (1.0 + np.cos(tilt)) / 2.0)
    ground = ghi * albedo * (1.0 - np.cos(tilt)) / 2.0
    return np.where(np.asarray(zenith_deg, dtype=float) < 90.0, beam + sky + ground, 0.0)


def pv_ac_per_unit(
    poa,
    temp_air_c,
    wind_ms,
    dc_ac_ratio: float = 1.3,
    gamma_per_c: float = -0.0035,
    loss_fraction: float = 0.14,
    eta_nom: float = 0.96,
) -> np.ndarray:
    """AC output per unit of AC rating from plane-of-array irradiance, air temperature and 10 m
    wind speed.

    Cell temperature: Faiman, `T_cell = T_air + POA / (u0 + u1 * wind)` with u0 25.0 and u1 6.84
    (pvlib defaults; PVWatts itself uses the Fuentes model, and 10 m wind overstates module
    cooling a little). DC power: PVWatts v5 eq. 8, `P_dc0 * POA / 1000 * (1 + gamma *
    (T_cell - 25)) * (1 - losses)` with `P_dc0 = dc_ac_ratio` per unit of AC. Defaults from the
    PVWatts v5 manual: gamma -0.0035 /degC ("premium" module), system losses 0.14 (soiling,
    shading, mismatch, wiring, connections, light-induced degradation, nameplate, availability,
    combined), inverter nominal efficiency 0.96 against the 0.9637 reference of eq. 10. The
    DC/AC ratio default 1.3 follows utility-scale practice (NREL ATB 2024 uses 1.34; PVWatts'
    own 1.1 dates from residential systems). Output is clipped at the AC rating (eq. 11) and is
    exactly zero when the DC side produces nothing.
    """
    poa = np.asarray(poa, dtype=float)
    t_cell = np.asarray(temp_air_c, dtype=float) + poa / (
        FAIMAN_U0 + FAIMAN_U1 * np.asarray(wind_ms, dtype=float)
    )
    p_dc = (
        dc_ac_ratio * poa / 1000.0 * (1.0 + gamma_per_c * (t_cell - 25.0)) * (1.0 - loss_fraction)
    )
    p_dc = np.clip(p_dc, 0.0, None)
    zeta = np.clip(
        p_dc * eta_nom, 1e-9, None
    )  # DC input over the inverter's DC rating, ac / eta_nom
    eta = eta_nom / INVERTER_REFERENCE_EFFICIENCY * (-0.0162 * zeta - 0.0059 / zeta + 0.9858)
    p_ac = np.clip(eta * p_dc, 0.0, 1.0)
    return np.where(p_dc > 0.0, p_ac, 0.0)
