"""The wind chain on synthetic inputs: the power curve, density normalisation, losses, the
mean-of-bounding-stamps rule for instantaneous variables, and the refusal of global-model wind."""

import numpy as np
import pandas as pd
import pytest

from caiso_platform.sim import wind
from caiso_platform.sim.plant import WindSpec, simulate_wind

TEHACHAPI = (35.10, -118.30)


def _spec(**kw):
    base = {
        "resource_id": "w",
        "site": "tehachapi",
        "lat": TEHACHAPI[0],
        "lon": TEHACHAPI[1],
        "ac_mw": 100.0,
    }
    return WindSpec(**{**base, **kw})


def _frame(stamps, v80, *, v10=None, temp=15.0, pressure=1013.25):
    n = len(stamps)
    return pd.DataFrame(
        {
            "wind_speed_80m": np.broadcast_to(v80, n).astype(float),
            "wind_speed_10m": np.broadcast_to(v80 if v10 is None else v10, n).astype(float),
            "temperature_2m": np.full(n, temp),
            "surface_pressure": np.full(n, pressure),
        },
        index=pd.DatetimeIndex(stamps, name="valid_time_utc"),
    )


def test_power_curve_shape():
    v = np.arange(0.0, 30.0, 0.1)
    p = wind.power_curve(v)
    assert (p[v < 3.0] == 0).all()
    assert (p[v >= 25.0] == 0).all()
    assert (p[(v >= 11.5) & (v < 25.0)] == 1).all()
    below_cut_out = p[v < 25.0]
    assert (np.diff(below_cut_out) >= 0).all()
    assert (p >= 0).all() and (p <= 1).all()


def test_power_curve_is_continuous_at_cut_in_and_rated():
    eps = 1e-9
    assert wind.power_curve(3.0 - eps) == pytest.approx(wind.power_curve(3.0 + eps), abs=1e-6)
    assert wind.power_curve(3.0) == 0.0
    assert wind.power_curve(11.5 - eps) == pytest.approx(wind.power_curve(11.5 + eps), abs=1e-6)
    assert wind.power_curve(11.5) == 1.0
    assert wind.power_curve(8.0) == pytest.approx((8.0**3 - 27.0) / (11.5**3 - 27.0))


def test_standard_air_density():
    assert wind.air_density(15.0, 1013.25) == pytest.approx(1.225, abs=1e-3)
    assert wind.air_density(25.0, 870.0) < wind.air_density(5.0, 870.0)


def test_density_matters_only_in_the_cubic_region():
    assert wind.wind_ac_per_unit(8.0, rho=1.0) < wind.wind_ac_per_unit(8.0, rho=1.225)
    assert wind.wind_ac_per_unit(14.0, rho=1.0) == wind.wind_ac_per_unit(14.0, rho=1.225)
    assert wind.wind_ac_per_unit(8.0, rho=1.225) == pytest.approx(wind.wind_ac_per_unit(8.0))


def test_losses_are_one_multiplicative_factor():
    v = np.linspace(0, 30, 301)
    np.testing.assert_allclose(
        wind.wind_ac_per_unit(v, loss_fraction=0.15), wind.power_curve(v) * 0.85, rtol=1e-12
    )
    assert wind.wind_ac_per_unit(v, loss_fraction=0.15).max() == pytest.approx(0.85)


def test_shear_is_identity_at_the_reference_height_and_increases_with_height():
    assert wind.shear_to_height(8.0, 80.0, 80.0) == 8.0
    assert wind.shear_to_height(8.0, 80.0, 120.0) > 8.0 > wind.shear_to_height(8.0, 80.0, 50.0)


def test_hour_beginning_value_is_the_mean_of_the_bounding_stamps():
    stamps = pd.date_range("2025-06-20 00:00", "2025-06-20 03:00", freq="h", tz="UTC")
    gen = simulate_wind(_spec(), _frame(stamps, np.array([6.0, 10.0, 10.0, 4.0])))
    assert gen.index.name == "ts_utc"
    assert list(gen.index) == list(stamps[:-1])  # the last stamp has no successor
    rho = wind.air_density(15.0, 1013.25)
    expected = 100.0 * wind.wind_ac_per_unit(np.array([8.0, 10.0, 7.0]), rho=rho)
    np.testing.assert_allclose(gen.to_numpy(), expected, rtol=1e-12)
    assert gen.iloc[1] == pytest.approx(100.0 * wind.power_curve(10.0) * 0.85, rel=1e-3)


def test_hub_height_applies_shear_only_when_it_differs_from_80_m():
    stamps = pd.date_range("2025-06-20 00:00", "2025-06-20 05:00", freq="h", tz="UTC")
    wx = _frame(stamps, 8.0)
    at_80 = simulate_wind(_spec(hub_height_m=80.0), wx)
    at_120 = simulate_wind(_spec(hub_height_m=120.0), wx)
    assert (at_120 > at_80).all()
    assert at_80.iloc[0] == pytest.approx(
        100.0 * wind.wind_ac_per_unit(8.0, rho=wind.air_density(15.0, 1013.25)), rel=1e-12
    )


def test_output_never_exceeds_the_rating_and_a_missing_stamp_drops_the_hour():
    stamps = pd.date_range("2025-06-20 00:00", "2025-06-20 05:00", freq="h", tz="UTC")
    wx = _frame(stamps, np.array([2.0, 13.0, 30.0, 12.0, 12.0, 12.0]))
    wx.loc[stamps[4], "surface_pressure"] = np.nan
    gen = simulate_wind(_spec(), wx)
    assert (gen <= 100.0).all() and (gen >= 0.0).all()
    assert stamps[3] not in gen.index and stamps[4] not in gen.index
    assert gen[stamps[0]] < 85.0 < gen[stamps[1]] + 1e-9  # 7.5 m/s then 21.5 m/s (rated)


def test_wind_from_archive_style_input_is_refused():
    stamps = pd.date_range("2025-06-20 00:00", "2025-06-20 05:00", freq="h", tz="UTC")
    archive = _frame(stamps, 8.0).drop(columns=["wind_speed_80m"])
    with pytest.raises(ValueError, match=r"0\.06 to 0\.23"):
        simulate_wind(_spec(), archive)
