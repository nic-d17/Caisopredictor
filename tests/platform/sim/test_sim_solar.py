"""The PV chain on synthetic inputs: sun position, tracker geometry, transposition closure, the
PVWatts power stage, and the hour-label rule that puts radiation stamped T at ts_utc = T - 1 h."""

import numpy as np
import pandas as pd
import pytest

from caiso_platform.sim import solar
from caiso_platform.sim.plant import SolarSpec, simulate_solar

MOJAVE = (35.05, -118.15)


def _frame(stamps, *, ghi, dni, dhi, temp=20.0, wind=2.0):
    n = len(stamps)
    return pd.DataFrame(
        {
            "shortwave_radiation": np.broadcast_to(ghi, n).astype(float),
            "direct_normal_irradiance": np.broadcast_to(dni, n).astype(float),
            "diffuse_radiation": np.broadcast_to(dhi, n).astype(float),
            "temperature_2m": np.full(n, temp),
            "wind_speed_10m": np.full(n, wind),
        },
        index=pd.DatetimeIndex(stamps, name="valid_time_utc"),
    )


def _spec(**kw):
    base = {
        "resource_id": "x",
        "site": "mojave",
        "lat": MOJAVE[0],
        "lon": MOJAVE[1],
        "ac_mw": 100.0,
    }
    return SolarSpec(**{**base, **kw})


# ---- sun position -------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("day", "eot_minutes"),
    [("2025-02-11", -14.2), ("2025-05-14", 3.7), ("2025-07-26", -6.5), ("2025-11-03", 16.4)],
)
def test_solar_noon_follows_longitude_and_the_equation_of_time(day, eot_minutes):
    minutes = pd.date_range(f"{day} 17:00", f"{day} 23:00", freq="1min", tz="UTC")
    zenith, _, _ = solar.solar_position(minutes, *MOJAVE)
    noon = minutes[int(np.argmin(zenith))]
    expected = pd.Timestamp(f"{day} 12:00", tz="UTC") - pd.Timedelta(
        hours=MOJAVE[1] / 15.0 + eot_minutes / 60.0
    )
    assert abs((noon - expected).total_seconds()) <= 3 * 60


def test_zenith_at_equinox_noon_is_the_latitude():
    minutes = pd.date_range("2025-03-20 17:00", "2025-03-20 23:00", freq="1min", tz="UTC")
    zenith, _, _ = solar.solar_position(minutes, *MOJAVE)
    assert zenith.min() == pytest.approx(abs(MOJAVE[0]), abs=1.0)


def test_sun_position_accepts_numpy_datetimes_and_returns_the_azimuth_convention():
    stamps = np.array(["2025-06-20T15:00", "2025-06-20T19:54", "2025-06-21T00:30"], "datetime64[s]")
    zenith, azimuth, e0 = solar.solar_position(stamps, *MOJAVE)
    assert zenith[1] == pytest.approx(35.05 - 23.44, abs=0.6)  # June solstice noon
    assert 45 < azimuth[0] < 180 < azimuth[2] < 315  # east of south in the morning, west after
    assert 1300 < e0[1] < 1400


# ---- transposition and tracker ----------------------------------------------------------------


def test_zero_tilt_poa_equals_ghi_when_the_components_close():
    stamps = pd.date_range("2025-06-20 13:00", "2025-06-21 03:00", freq="h", tz="UTC")
    zenith, azimuth, e0 = solar.solar_position(stamps, *MOJAVE)
    day = zenith < 85
    dni = np.where(day, 800.0, 0.0)
    dhi = np.where(day, 120.0, 0.0)
    ghi = dni * np.cos(np.radians(zenith)) + dhi
    poa = solar.poa_irradiance(dni, dhi, ghi, zenith, azimuth, 0.0, 180.0, e0)
    np.testing.assert_allclose(poa[day], ghi[day], rtol=1e-12)


def test_tracker_rotation_is_bounded_and_faces_east_then_west():
    stamps = pd.date_range("2025-06-20 12:30", "2025-06-21 03:30", freq="h", tz="UTC")
    zenith, azimuth, _ = solar.solar_position(stamps, *MOJAVE)
    tilt, surface_azimuth = solar.tracker_orientation(zenith, azimuth, max_angle_deg=60.0)
    assert (tilt >= 0).all() and (tilt <= 60.0).all()
    up = (zenith < 90) & (tilt > 0)
    morning = up & (azimuth < 180)
    afternoon = up & (azimuth > 180)
    assert morning.any() and afternoon.any()
    assert (surface_azimuth[morning] == 90.0).all()
    assert (surface_azimuth[afternoon] == 270.0).all()
    assert (tilt[zenith >= 90] == 0).all()


def test_backtracking_flattens_the_tracker_at_low_sun():
    zenith, azimuth = np.array([80.0, 30.0]), np.array([100.0, 100.0])
    tracked, _ = solar.tracker_orientation(zenith, azimuth, gcr=0.35, backtrack=True)
    free, _ = solar.tracker_orientation(zenith, azimuth, gcr=0.35, backtrack=False)
    assert tracked[0] < free[0]  # low sun: rotated back towards flat to avoid row shading
    assert tracked[1] == pytest.approx(free[1])  # high sun: no correction


# ---- power stage --------------------------------------------------------------------------------


def test_clipping_at_the_ac_rating():
    assert solar.pv_ac_per_unit(1000.0, 25.0, 0.0, dc_ac_ratio=1.5) == 1.0
    assert solar.pv_ac_per_unit(1000.0, 25.0, 0.0, dc_ac_ratio=1.0) < 1.0
    poa = np.linspace(0, 1400, 141)
    assert (solar.pv_ac_per_unit(poa, 10.0, 0.0, dc_ac_ratio=1.5) <= 1.0).all()
    assert solar.pv_ac_per_unit(0.0, 25.0, 0.0) == 0.0


def test_ac_power_is_monotone_in_irradiance_temperature_and_wind():
    poa = np.linspace(0, 1400, 281)
    assert (np.diff(solar.pv_ac_per_unit(poa, 30.0, 1.0)) >= 0).all()
    temp = np.linspace(-10, 50, 61)
    assert (np.diff(solar.pv_ac_per_unit(800.0, temp, 1.0)) <= 0).all()
    wind = np.linspace(0, 15, 31)
    assert (np.diff(solar.pv_ac_per_unit(800.0, 30.0, wind)) >= 0).all()


# ---- the plant: night, scaling, hour labels -------------------------------------------------


def test_night_is_exactly_zero_even_with_radiation_injected():
    # 05:00-08:00 UTC on a June night at Mojave (22:00-01:00 Pacific): the sun is well down.
    stamps = pd.date_range("2025-06-20 05:00", "2025-06-20 08:00", freq="h", tz="UTC")
    gen = simulate_solar(_spec(), _frame(stamps, ghi=0.0, dni=0.0, dhi=0.0))
    assert len(gen) == 3 and (gen == 0.0).all()
    injected = simulate_solar(_spec(), _frame(stamps, ghi=50.0, dni=200.0, dhi=30.0))
    assert (injected == 0.0).all()
    fixed = simulate_solar(_spec(mount="fixed"), _frame(stamps, ghi=50.0, dni=200.0, dhi=30.0))
    assert (fixed == 0.0).all()


def test_output_scales_exactly_with_the_rating_and_never_exceeds_it():
    stamps = pd.date_range("2025-06-20 12:00", "2025-06-21 04:00", freq="h", tz="UTC")
    wx = _frame(stamps, ghi=900.0, dni=950.0, dhi=100.0, temp=30.0)
    small, large = simulate_solar(_spec(ac_mw=100.0), wx), simulate_solar(_spec(ac_mw=200.0), wx)
    assert (large.to_numpy() == 2.0 * small.to_numpy()).all()
    assert small.max() > 50 and (small <= 100.0).all() and (small >= 0.0).all()


def test_radiation_stamped_t_lands_at_ts_utc_t_minus_one_hour_and_nowhere_else():
    t = pd.Timestamp("2025-06-20 20:00", tz="UTC")  # 13:00 Pacific, the sun is high
    stamps = pd.date_range(t - pd.Timedelta(hours=2), t + pd.Timedelta(hours=1), freq="h", tz="UTC")
    ghi = np.where(stamps == t, 900.0, 0.0)
    wx = _frame(stamps, ghi=ghi, dni=np.where(stamps == t, 950.0, 0.0), dhi=ghi * 0.1)
    gen = simulate_solar(_spec(), wx)
    assert gen.index.name == "ts_utc"
    # The first stamp has no predecessor for the temperature mean, so three hours remain.
    assert list(gen.index) == list(stamps[1:] - pd.Timedelta(hours=1))
    assert gen[t - pd.Timedelta(hours=1)] > 0
    assert (gen.drop(t - pd.Timedelta(hours=1)) == 0).all()


def test_a_missing_input_drops_the_hour_instead_of_zeroing_it():
    stamps = pd.date_range("2025-06-20 17:00", "2025-06-20 22:00", freq="h", tz="UTC")
    wx = _frame(stamps, ghi=800.0, dni=850.0, dhi=90.0)
    wx.loc[stamps[3], "temperature_2m"] = np.nan
    gen = simulate_solar(_spec(), wx)
    # stamp 3 feeds the hours beginning at stamps[2] (as t + 1 h) and stamps[3] (as t).
    assert stamps[2] not in gen.index and stamps[3] not in gen.index
    assert (gen > 0).all()


def test_fixed_mount_uses_tilt_and_azimuth_and_unknown_mounts_are_refused():
    stamps = pd.date_range("2025-12-20 17:00", "2025-12-20 23:00", freq="h", tz="UTC")
    wx = _frame(stamps, ghi=500.0, dni=800.0, dhi=80.0)
    south = simulate_solar(_spec(mount="fixed", tilt_deg=30.0, azimuth_deg=180.0), wx)
    flat = simulate_solar(_spec(mount="fixed", tilt_deg=0.0), wx)
    assert south.sum() > flat.sum()  # winter sun: a south-facing tilt beats horizontal
    with pytest.raises(ValueError, match="mount"):
        simulate_solar(_spec(mount="dual"), wx)
