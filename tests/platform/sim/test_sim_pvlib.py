"""Cross-check of the numpy PV chain against pvlib (SPA, `singleaxis`, `get_total_irradiance`,
`faiman`, `pvwatts_dc`, `pvwatts` inverter) on a synthetic clear June day. pvlib is in no
requirements file; the test runs only where it is installed and is skipped elsewhere."""

import numpy as np
import pandas as pd
import pytest

from caiso_platform.sim import solar

pvlib = pytest.importorskip("pvlib")

MOJAVE = (35.05, -118.15)


def _day():
    mid = pd.date_range("2025-06-20 11:30", "2025-06-21 04:30", freq="h", tz="UTC")
    zenith, azimuth, e0 = solar.solar_position(mid, *MOJAVE)
    up = zenith < 88
    dni = np.where(up, 850.0, 0.0)
    dhi = np.where(up, 100.0, 0.0)
    ghi = dni * np.cos(np.radians(zenith)) + dhi
    return mid, zenith, azimuth, e0, dni, dhi, ghi


def test_sun_position_is_within_0_6_deg_of_spa():
    mid, zenith, azimuth, _, _, _, _ = _day()
    spa = pvlib.solarposition.get_solarposition(mid, *MOJAVE)
    day = zenith < 90
    assert np.abs(zenith - spa["zenith"].to_numpy())[day].max() < 0.6
    az_err = (azimuth - spa["azimuth"].to_numpy() + 180) % 360 - 180
    assert np.abs(az_err)[day].max() < 1.0


def test_tracker_transposition_and_power_match_pvlib():
    _mid, zenith, azimuth, e0, dni, dhi, ghi = _day()
    tilt, surface_azimuth = solar.tracker_orientation(zenith, azimuth)
    tracked = pvlib.tracking.singleaxis(
        zenith, azimuth, axis_tilt=0, axis_azimuth=180, max_angle=60, backtrack=True, gcr=0.35
    )
    pv_tilt = np.nan_to_num(np.asarray(tracked["surface_tilt"], dtype=float))
    pv_az = np.nan_to_num(np.asarray(tracked["surface_azimuth"], dtype=float), nan=90.0)
    day = (zenith < 90) & (tilt > 0.5)
    assert np.abs(tilt - pv_tilt)[day].max() < 0.5
    assert (surface_azimuth[day] == pv_az[day]).all()

    poa = solar.poa_irradiance(dni, dhi, ghi, zenith, azimuth, tilt, surface_azimuth, e0)
    total = pvlib.irradiance.get_total_irradiance(
        tilt, surface_azimuth, zenith, azimuth, dni, ghi, dhi,
        dni_extra=e0, model="haydavies", albedo=0.2,
    )  # fmt: skip
    pv_poa = np.nan_to_num(np.asarray(total["poa_global"], dtype=float))
    assert np.abs(poa - pv_poa)[zenith < 89].max() < 2.0  # W/m2
    assert poa.sum() == pytest.approx(pv_poa.sum(), rel=2e-3)

    temp_air, wind = 30.0, 2.0
    ours = solar.pv_ac_per_unit(poa, temp_air, wind)
    cell = pvlib.temperature.faiman(pv_poa, temp_air, wind)
    pdc = pvlib.pvsystem.pvwatts_dc(pv_poa, cell, pdc0=1.3, gamma_pdc=-0.0035) * (1 - 0.14)
    pac = np.asarray(pvlib.inverter.pvwatts(pdc, pdc0=1.0 / 0.96, eta_inv_nom=0.96), dtype=float)
    assert np.abs(ours - np.nan_to_num(pac)).max() < 0.01
    assert ours.sum() == pytest.approx(np.nan_to_num(pac).sum(), rel=2e-3)
