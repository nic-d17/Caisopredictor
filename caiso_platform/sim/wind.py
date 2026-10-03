"""Wind-plant physics, per unit of rated power, vectorised numpy.

A generic pitch-regulated turbine: a cubic power curve between cut-in and rated speed, flat to
cut-out, with the IEC 61400-12-1 density normalisation of the hub-height speed and one
multiplicative loss. No specific turbine is claimed; the rated speed is the exposed knob (at
Tehachapi it moves the capacity factor from 0.44 to 0.34 between 10.5 and 12.5 m/s).

Not modelled: wakes, direction effects, icing, high-wind hysteresis, availability by season.
"""

from __future__ import annotations

import numpy as np

STANDARD_AIR_DENSITY = 1.225  # kg/m3, sea level at 15 degC
GAS_CONSTANT_DRY_AIR = 287.05  # J/kg/K


def air_density(temp_c, pressure_hpa) -> np.ndarray:
    """Dry-air density, kg/m3, from 2 m temperature and surface pressure (ideal gas)."""
    return (
        np.asarray(pressure_hpa, dtype=float)
        * 100.0
        / (GAS_CONSTANT_DRY_AIR * (np.asarray(temp_c, dtype=float) + 273.15))
    )


def shear_to_height(v_ref, z_ref: float, z_hub: float, alpha: float = 1 / 7) -> np.ndarray:
    """Power-law extrapolation of a wind speed from height z_ref to z_hub. The 1/7 exponent is
    a neutral-stability convention; the real exponent at the passes is about 0.1 by day and
    0.3 at night, so the extrapolation is only used when the hub height differs from the
    80 m level the weather carries."""
    return np.asarray(v_ref, dtype=float) * (z_hub / z_ref) ** alpha


def power_curve(
    v_ms, cut_in: float = 3.0, rated: float = 11.5, cut_out: float = 25.0
) -> np.ndarray:
    """Per-unit power from hub-height speed: 0 below cut-in and at or above cut-out,
    `(v^3 - v_in^3) / (v_r^3 - v_in^3)` between cut-in and rated, 1 from rated to cut-out.
    Continuous at cut-in and at rated. Defaults 3.0, 11.5 and 25.0 m/s."""
    v = np.asarray(v_ms, dtype=float)
    p = np.clip((v**3 - cut_in**3) / (rated**3 - cut_in**3), 0.0, 1.0)
    return np.where((v < cut_in) | (v >= cut_out), 0.0, p)


def wind_ac_per_unit(
    v_hub_ms,
    rho=None,
    loss_fraction: float = 0.15,
    cut_in: float = 3.0,
    rated: float = 11.5,
    cut_out: float = 25.0,
) -> np.ndarray:
    """Net AC output per unit of rated power. With `rho`, the speed is first normalised to
    standard density, `v * (rho / 1.225)^(1/3)` (IEC 61400-12-1 for pitch-regulated
    turbines; at Tehachapi's 1,285 m this costs about 8% of annual energy). The single loss
    factor (default 0.15: wakes, electrical, availability) sits inside the 13-18% range NREL
    ATB 2024 gives for land-based wind and is an assumption, not a measurement."""
    v = np.asarray(v_hub_ms, dtype=float)
    if rho is not None:
        v = v * (np.asarray(rho, dtype=float) / STANDARD_AIR_DENSITY) ** (1.0 / 3.0)
    return power_curve(v, cut_in=cut_in, rated=rated, cut_out=cut_out) * (1.0 - loss_fraction)
