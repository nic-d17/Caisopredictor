"""The resource-generation fact step on a tiny synthetic lake: files match the derived
registry, every portfolio resource lands with its weather provenance, and the 23- and 25-hour
Pacific days carry 23 and 25 hours."""

import json

import numpy as np
import pandas as pd
import pyarrow.parquet as pq
import pytest

from caiso_platform import schemas
from caiso_platform.facts import generation
from caiso_platform.io import read_parquet
from caiso_platform.sim import plant

DAYS = ("2025-11-02", "2026-03-08")  # fall-back (25 hours) and spring-forward (23 hours)


def _stamps(day):
    start = pd.Timestamp(day, tz="America/Los_Angeles").tz_convert("UTC") - pd.Timedelta(hours=2)
    return pd.date_range(start, start + pd.Timedelta(hours=30), freq="h")


def _write_lake(ctx):
    stamps = _stamps(DAYS[0]).append(_stamps(DAYS[1]))
    text = stamps.strftime("%Y-%m-%d %H:%M:%S+00:00")
    solar_rows, wind_rows = [], []
    for site in ("mojave", "desert_center"):
        solar_rows.append(
            pd.DataFrame(
                {
                    "valid_time_utc": text,
                    "site": site,
                    "shortwave_radiation": 500.0,
                    "direct_normal_irradiance": 700.0,
                    "diffuse_radiation": 80.0,
                    "temperature_2m": 18.0,
                    "wind_speed_10m": 3.0,
                }
            )
        )
    for site in ("tehachapi", "san_gorgonio"):
        wind_rows.append(
            pd.DataFrame(
                {
                    "valid_time_utc": text,
                    "site": site,
                    "wind_speed_80m": np.linspace(4.0, 14.0, len(stamps)),
                    "wind_speed_10m": 5.0,
                    "temperature_2m": 12.0,
                    "surface_pressure": 880.0,
                }
            )
        )
    raw = ctx.lake_raw_dir / "resource_weather"
    raw.mkdir()
    for name, frames in (("resource_wx_solar", solar_rows), ("resource_wx_wind", wind_rows)):
        spec = schemas.RAW[name]
        frame = pd.concat(frames).sort_values(list(spec.key))[list(spec.columns)]
        frame.to_csv(schemas.raw_path(name, ctx.lake_raw_dir, ctx.node), index=False)
    archive, hist = "https://archive.example", "https://hist.example"
    sites = pd.DataFrame(
        [
            ["mojave", "solar", archive, "ecmwf_ifs", 35.05, -118.15, 35.04, -118.17, 831.0],
            ["tehachapi", "wind", hist, "gfs_hrrr", 35.10, -118.30, 35.10, -118.29, 1285.0],
        ],
        columns=list(schemas.RAW["resource_wx_sites"].columns),
    )
    sites.to_csv(schemas.raw_path("resource_wx_sites", ctx.lake_raw_dir, ctx.node), index=False)


def test_generation_and_registry_land_with_the_registry_schema(tmp_lake_ctx):
    _write_lake(tmp_lake_ctx)
    results = generation.build(tmp_lake_ctx)
    assert [r.table for r in results] == ["resource_generation", "resource_registry"]
    for r in results:
        assert pq.read_schema(r.path).equals(schemas.arrow_schema(r.table)), r.table
    registry = read_parquet("resource_registry", tmp_lake_ctx)
    assert sorted(registry["resource_id"]) == sorted(
        plant.portfolio_table(tmp_lake_ctx)["resource_id"]
    )
    assert (registry["origin"] == "portfolio").all()
    assert (registry["sim_version"] == plant.SIM_VERSION).all()
    assert (registry["node"] == tmp_lake_ctx.node).all()
    by_id = registry.set_index("resource_id")
    assert by_id.at["solar_mojave_100mw", "weather_model"] == "ecmwf_ifs"
    assert by_id.at["solar_mojave_100mw", "grid_elevation_m"] == 831.0
    assert by_id.at["wind_tehachapi_100mw", "weather_endpoint"] == "https://hist.example"
    assert pd.isna(by_id.at["solar_desert_center_100mw", "weather_model"])  # not in sites.csv
    params = json.loads(by_id.at["solar_mojave_100mw", "params_json"])
    assert params["mount"] == "hsat" and params["dc_ac_ratio"] == 1.3 and params["ac_mw"] == 100.0
    assert json.loads(by_id.at["wind_tehachapi_100mw", "params_json"])["rated_speed_ms"] == 11.5


def test_dst_days_carry_23_and_25_hours(tmp_lake_ctx):
    _write_lake(tmp_lake_ctx)
    gen, registry = generation.simulate_portfolio(tmp_lake_ctx)
    assert list(gen.columns) == schemas.column_names("resource_generation")
    assert (gen["potential_mw"] >= 0).all() and (gen["potential_mw"] <= 100.0).all()
    pacific_day = gen["ts_utc"].dt.tz_convert("America/Los_Angeles").dt.strftime("%Y-%m-%d")
    counts = gen.groupby(["resource_id", pacific_day]).size()
    for resource_id in registry["resource_id"]:
        assert counts[(resource_id, DAYS[0])] == 25
        assert counts[(resource_id, DAYS[1])] == 23
    periods = registry.set_index("resource_id")[["period_start_utc", "period_end_utc"]]
    assert (periods["period_start_utc"] == gen["ts_utc"].min()).all()
    assert str(gen["ts_utc"].dt.tz) == "UTC"


def test_a_resource_without_weather_fails_loudly(tmp_lake_ctx):
    _write_lake(tmp_lake_ctx)
    path = schemas.raw_path("resource_wx_wind", tmp_lake_ctx.lake_raw_dir, tmp_lake_ctx.node)
    frame = pd.read_csv(path)
    frame[frame["site"] != "san_gorgonio"].to_csv(path, index=False)
    with pytest.raises(ValueError, match="san_gorgonio"):
        generation.simulate_portfolio(tmp_lake_ctx)
