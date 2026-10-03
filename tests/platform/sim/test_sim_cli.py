"""`python -m caiso_platform simulate` without dbt: the physics-only path on a named site, the
window rule, resource ids, and the refusals (arbitrary point without a fetch, archive-style
wind). The settle path is covered by the warehouse tests."""

from datetime import date

import pandas as pd
import pytest

from caiso_platform.sim import cli, plant


def test_no_settle_prints_a_capacity_factor_for_a_named_site(capsys):
    rc = cli.main(["--type", "solar", "--mw", "100", "--site", "mojave", "--no-settle"])
    out = capsys.readouterr().out
    assert rc == 0
    assert "capacity_factor" in out and "solar_mojave_100mw" in out
    rows = [line.split() for line in out.splitlines() if line.strip().startswith("202")]
    full_years = [r for r in rows if r[3] == "True"]
    assert full_years, out
    assert all(0.2 < float(r[-1]) < 0.5 for r in full_years), out


def test_an_arbitrary_point_needs_a_fetch(capsys):
    rc = cli.main(
        ["--type", "solar", "--mw", "50", "--lat", "36.3", "--lon", "-120.2", "--name", "x"]
    )
    err = capsys.readouterr().err
    assert rc == 2
    assert "no cached weather" in err and "--weather fetch" in err
    assert cli.main(["--type", "solar", "--mw", "50", "--lat", "36.3"]) == 2
    assert "--name" in capsys.readouterr().err


def test_archive_style_wind_is_refused_by_the_command(tmp_path, monkeypatch, capsys):
    lake = tmp_path / "lake_raw"
    (lake / "resource_weather").mkdir(parents=True)
    stamps = pd.date_range("2025-06-20 00:00", "2025-06-20 23:00", freq="h", tz="UTC")
    pd.DataFrame(
        {
            "valid_time_utc": stamps.strftime("%Y-%m-%d %H:%M:%S+00:00"),
            "site": "tehachapi",
            "wind_speed_10m": 7.0,
            "temperature_2m": 15.0,
            "surface_pressure": 880.0,
        }
    ).to_csv(lake / "resource_weather" / "wind.csv", index=False)
    monkeypatch.setenv("CAISO_LAKE_RAW_DIR", str(lake))
    rc = cli.main(["--type", "wind", "--mw", "100", "--site", "tehachapi", "--no-settle"])
    assert rc == 2
    assert "0.06 to 0.23" in capsys.readouterr().err


def test_window_keeps_the_pacific_delivery_days_inclusive():
    hours = pd.date_range("2025-03-08 00:00", "2025-03-12 23:00", freq="h", tz="UTC")
    gen = pd.Series(1.0, index=hours)
    kept = cli.window(gen, date(2025, 3, 9), date(2025, 3, 10))
    assert kept.index.min() == pd.Timestamp("2025-03-09 08:00", tz="UTC")  # 00:00 PST
    assert kept.index.max() == pd.Timestamp("2025-03-11 06:00", tz="UTC")  # 23:00 PDT
    assert len(kept) == 47  # the 23-hour spring-forward day plus a 24-hour day
    assert len(cli.window(gen, None, None)) == len(gen)


def test_specs_from_arguments():
    a = cli.build_parser().parse_args(["--type", "solar", "--mw", "150.5", "--site", "mojave"])
    spec = cli.make_spec(a, "mojave", 35.05, -118.15)
    assert isinstance(spec, plant.SolarSpec)
    assert spec.resource_id == "solar_mojave_150.5mw" and spec.loss_fraction == 0.14
    a = cli.build_parser().parse_args(
        ["--type", "solar", "--mw", "100", "--site", "mojave", "--mount", "fixed", "--tilt", "30"]
    )
    fixed = cli.make_spec(a, "mojave", 35.05, -118.15)
    assert fixed.resource_id == "solar_mojave_100mw_fixed" and fixed.tilt_deg == 30.0
    argv = "--type wind --mw 100 --site tehachapi --rated-speed 10.5 --losses 0.1".split()
    wind = cli.make_spec(cli.build_parser().parse_args(argv), "tehachapi", 35.1, -118.3)
    assert isinstance(wind, plant.WindSpec)
    assert (wind.rated_speed_ms, wind.loss_fraction, wind.hub_height_m) == (10.5, 0.1, 80.0)


def test_yearly_physics_flags_partial_years():
    hours = pd.date_range("2025-01-01 08:00", "2025-12-31 07:00", freq="h", tz="UTC")
    table = cli.yearly_physics(pd.Series(50.0, index=hours), 100.0)
    assert table["year"].tolist() == [2025] and table["is_full_year"].iloc[0]
    assert table["capacity_factor"].iloc[0] == pytest.approx(0.5)
    partial = cli.yearly_physics(pd.Series(50.0, index=hours[:1000]), 100.0)
    assert not partial["is_full_year"].iloc[0]
