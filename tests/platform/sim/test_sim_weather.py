"""The Open-Meteo fetchers against recorded responses (six hours of one site per endpoint,
trimmed from real documents) through an injected `get`: registry layout, timestamp format,
request parameters, the null policy, the sites snapshot and idempotent upserts."""

import copy
import json
import re
from datetime import date
from pathlib import Path

import pandas as pd
import pytest

from caiso_platform import schemas
from caiso_platform.ingest import resource_weather as rw
from caiso_platform.io import upsert_csv

FIXTURES = Path(__file__).parent / "fixtures"
STAMP = re.compile(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}\+00:00$")


class FakeGet:
    """Answers every request with the recorded document of its endpoint and records the calls."""

    def __init__(self, override=None):
        self.docs = {
            rw.SOLAR_ENDPOINT: json.loads((FIXTURES / "open_meteo_solar_mojave.json").read_text()),
            rw.WIND_ENDPOINT: json.loads((FIXTURES / "open_meteo_wind_tehachapi.json").read_text()),
        }
        if override:
            self.docs.update(override)
        self.calls = []

    def __call__(self, url, params=None, timeout=None):
        self.calls.append((url, dict(params or {}), timeout))
        doc = copy.deepcopy(self.docs[url])
        return _Response(doc)


class _Response:
    def __init__(self, doc):
        self.doc = doc

    def raise_for_status(self):
        pass

    def json(self):
        return self.doc


@pytest.fixture(autouse=True)
def _no_pauses(monkeypatch):
    monkeypatch.setattr(rw, "PAUSE_SECONDS", 0)
    monkeypatch.setattr(rw, "BACKOFF_SECONDS", (0, 0, 0))


def test_solar_window_has_the_registry_layout():
    get = FakeGet()
    frame = rw.fetch_solar_window(date(2023, 4, 1), date(2023, 4, 2), get=get)
    spec = schemas.RAW["resource_wx_solar"]
    assert list(frame.columns) == list(spec.columns)
    assert sorted(frame["site"].unique()) == ["desert_center", "mojave"]
    assert len(frame) == 12  # six recorded hours, long layout, one row per site and hour
    assert frame["valid_time_utc"].map(lambda s: bool(STAMP.match(s))).all()
    assert frame["valid_time_utc"].iloc[0] == "2023-04-01 00:00:00+00:00"
    key = list(spec.key)
    assert frame.equals(frame.sort_values(key).reset_index(drop=True))
    assert frame["shortwave_radiation"].dtype == "float64"
    assert [url for url, _, _ in get.calls] == [rw.SOLAR_ENDPOINT] * 2
    for _, params, timeout in get.calls:
        assert params["models"] == "ecmwf_ifs"
        assert params["timezone"] == "UTC" and params["wind_speed_unit"] == "ms"
        assert params["hourly"] == ",".join(rw.value_columns("solar"))
        assert (params["start_date"], params["end_date"]) == ("2023-04-01", "2023-04-01")
        assert timeout == rw.TIMEOUT_SECONDS


def test_wind_window_has_the_registry_layout_and_pins_hrrr():
    get = FakeGet()
    frame = rw.fetch_wind_window(date(2023, 4, 1), date(2023, 4, 2), get=get)
    spec = schemas.RAW["resource_wx_wind"]
    assert list(frame.columns) == list(spec.columns)
    assert sorted(frame["site"].unique()) == ["san_gorgonio", "tehachapi"]
    assert frame["valid_time_utc"].map(lambda s: bool(STAMP.match(s))).all()
    assert all(p["models"] == "gfs_hrrr" for _, p, _ in get.calls)
    assert all(u == rw.WIND_ENDPOINT for u, _, _ in get.calls)
    assert frame.loc[frame["site"] == "tehachapi", "wind_speed_80m"].iloc[0] == 6.91


def test_one_request_per_site_and_calendar_year():
    assert rw._year_windows(date(2023, 4, 1), date(2025, 1, 1)) == [
        (date(2023, 4, 1), date(2023, 12, 31)),
        (date(2024, 1, 1), date(2024, 12, 31)),
    ]
    assert rw._year_windows(date(2024, 5, 1), date(2024, 5, 1)) == []
    get = FakeGet()
    rw.fetch_solar_window(date(2023, 4, 1), date(2025, 1, 1), get=get)
    assert len(get.calls) == 4
    assert [p["start_date"] for _, p, _ in get.calls] == ["2023-04-01", "2024-01-01"] * 2


def test_a_null_filled_response_raises():
    doc = json.loads((FIXTURES / "open_meteo_wind_tehachapi.json").read_text())
    for k in doc["hourly"]:
        if k != "time":
            doc["hourly"][k] = [None] * len(doc["hourly"]["time"])
    with pytest.raises(ValueError, match="no wind values"):
        rw.fetch_wind_window(
            date(2023, 4, 1), date(2023, 4, 2), get=FakeGet({rw.WIND_ENDPOINT: doc})
        )


def test_a_not_yet_available_tail_is_dropped_but_an_interior_null_is_kept():
    doc = json.loads((FIXTURES / "open_meteo_solar_mojave.json").read_text())
    for k in doc["hourly"]:
        if k != "time":
            doc["hourly"][k][-2:] = [None, None]
    doc["hourly"]["temperature_2m"][2] = None
    frame = rw.fetch_solar_window(
        date(2023, 4, 1), date(2023, 4, 2), get=FakeGet({rw.SOLAR_ENDPOINT: doc})
    )
    assert len(frame) == 8  # four stamps kept, two sites
    assert frame["valid_time_utc"].max() == "2023-04-01 03:00:00+00:00"
    assert frame["temperature_2m"].isna().sum() == 2


def test_sites_snapshot_has_one_row_per_site_and_kind():
    get = FakeGet()
    sites = rw.fetch_sites(get=get)
    spec = schemas.RAW["resource_wx_sites"]
    assert list(sites.columns) == list(spec.columns)
    assert sites[["site", "kind"]].values.tolist() == [
        ["desert_center", "solar"],
        ["mojave", "solar"],
        ["san_gorgonio", "wind"],
        ["tehachapi", "wind"],
    ]
    mojave = sites.set_index(["site", "kind"]).loc[("mojave", "solar")]
    assert (mojave["grid_latitude"], mojave["grid_longitude"]) == (35.043934, -118.16794)
    assert mojave["grid_elevation_m"] == 831.0
    assert (mojave["requested_latitude"], mojave["requested_longitude"]) == (35.05, -118.15)
    assert mojave["endpoint"] == rw.SOLAR_ENDPOINT and mojave["model"] == "ecmwf_ifs"
    assert len(get.calls) == 4 and all(p["start_date"] == p["end_date"] for _, p, _ in get.calls)


def test_upserting_a_fetched_frame_twice_leaves_the_file_unchanged(tmp_path):
    for name, fetch in (
        ("resource_wx_solar", rw.fetch_solar_window),
        ("resource_wx_wind", rw.fetch_wind_window),
    ):
        spec = schemas.RAW[name]
        path = tmp_path / spec.path
        frame = fetch(date(2023, 4, 1), date(2023, 4, 2), get=FakeGet())
        first = upsert_csv(path, frame, key=spec.key)
        before = path.read_bytes()
        again = upsert_csv(path, frame, key=spec.key)
        assert (first.rows_added, again.rows_added, again.rows_changed) == (len(frame), 0, 0)
        assert path.read_bytes() == before
        assert path.read_text().splitlines()[0] == ",".join(spec.columns)
        assert pd.read_csv(path).equals(
            pd.read_csv(path).sort_values(list(spec.key)).reset_index(drop=True)
        )


def test_retries_then_gives_up():
    class Flaky:
        def __init__(self):
            self.n = 0

        def __call__(self, url, params=None, timeout=None):
            self.n += 1
            raise OSError("boom")

    flaky = Flaky()
    with pytest.raises(RuntimeError, match="after retries"):
        rw.fetch_site_window(
            "solar", "mojave", 35.05, -118.15, date(2023, 4, 1), date(2023, 4, 2), get=flaky
        )
    assert flaky.n == 4


@pytest.mark.network
def test_live_endpoints_report_the_expected_variables_and_units():
    """One day for one site from each endpoint; checks names and units, nothing is written."""
    from caiso_platform import estimator_api as est

    for kind, expected_units in (
        ("solar", {"shortwave_radiation": "W/m²", "direct_normal_irradiance": "W/m²",
                   "diffuse_radiation": "W/m²", "temperature_2m": "°C", "wind_speed_10m": "m/s"}),
        ("wind", {"wind_speed_80m": "m/s", "wind_speed_10m": "m/s", "temperature_2m": "°C",
                  "surface_pressure": "hPa"}),
    ):  # fmt: skip
        _site, lat, lon = rw.portfolio_sites(kind)[0]
        params = {
            "latitude": f"{lat:.4f}",
            "longitude": f"{lon:.4f}",
            "hourly": ",".join(rw.value_columns(kind)),
            "start_date": "2025-06-20",
            "end_date": "2025-06-20",
            "timezone": "UTC",
            "wind_speed_unit": "ms",
            "models": rw.KINDS[kind]["model"],
        }
        doc = rw._request(est.SESSION.get, rw.KINDS[kind]["endpoint"], params)
        assert {k: v for k, v in doc["hourly_units"].items() if k != "time"} == expected_units
        assert len(doc["hourly"]["time"]) == 24
