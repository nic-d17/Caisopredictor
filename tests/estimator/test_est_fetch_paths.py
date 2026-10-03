"""The network paths of the forecaster on synthetic payloads, with the session's `get` and
`time.sleep` replaced on those objects (never on a name of the forecaster module, which a
package split would leave unpatched where it matters): OASIS retries and chunking, the
resume-from-cache-end rule, the outage workbook parse, Open-Meteo's multi-site JSON and its
retry branch, and the two weather fetchers' request parameters and written caches."""

import io
import math
import zipfile
from datetime import date, timedelta
from types import SimpleNamespace

import openpyxl
import pandas as pd
import pytest
import requests

import caiso_dam_estimator as est


class FakeResponse:
    def __init__(self, content=b"", status=200, json_body=None):
        self.content = content
        self.status_code = status
        self.ok = status < 400
        self._json = json_body

    def raise_for_status(self):
        if not self.ok:
            raise requests.HTTPError(f"{self.status_code} error")

    def json(self):
        return self._json


@pytest.fixture
def session(monkeypatch):
    """Records every request; `responses` is a list consumed in order, or a callable."""
    calls = []
    state = SimpleNamespace(calls=calls, responses=[])

    def get(url, params=None, timeout=None, **kwargs):
        calls.append({"url": url, "params": dict(params or {}), "timeout": timeout})
        if callable(state.responses):
            return state.responses(url, params)
        return state.responses.pop(0)

    monkeypatch.setattr(est.SESSION, "get", get)
    return state


@pytest.fixture
def sleeps(monkeypatch):
    import time

    recorded = []
    monkeypatch.setattr(time, "sleep", lambda s: recorded.append(s))
    return recorded


def _zip(name: str, body: bytes) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(name, body)
    return buf.getvalue()


def _lmp_csv(start: date, end: date) -> bytes:
    hours = pd.date_range(f"{start}", f"{end}", freq="h", tz="UTC", inclusive="left")
    rows = ["INTERVALSTARTTIME_GMT,LMP_TYPE,MW"]
    for ts in hours:
        stamp = ts.strftime("%Y-%m-%dT%H:%M:%S-00:00")
        rows.append(f"{stamp},LMP,{float(ts.hour)}")
        rows.append(f"{stamp},MCC,0.0")
    return ("\n".join(rows) + "\n").encode()


def _oasis_server(url, params):
    start = date.fromisoformat(
        f"{params['startdatetime'][:4]}-{params['startdatetime'][4:6]}-{params['startdatetime'][6:8]}"
    )
    end = date.fromisoformat(
        f"{params['enddatetime'][:4]}-{params['enddatetime'][4:6]}-{params['enddatetime'][6:8]}"
    )
    return FakeResponse(_zip("report.csv", _lmp_csv(start, end)))


# --- _oasis_chunk ---------------------------------------------------------------------------


def test_oasis_chunk_returns_the_csv_member(session, sleeps):
    session.responses = [FakeResponse(_zip("x.csv", _lmp_csv(date(2026, 1, 1), date(2026, 1, 2))))]
    out = est._oasis_chunk(
        {"queryname": "PRC_LMP", "node": "N"}, date(2026, 1, 1), date(2026, 1, 2)
    )
    assert len(out) == 48 and list(out.columns) == ["INTERVALSTARTTIME_GMT", "LMP_TYPE", "MW"]
    assert session.calls[0]["url"] == est.OASIS_URL and session.calls[0]["timeout"] == 600
    assert session.calls[0]["params"] == {
        "startdatetime": "20260101T00:00-0000",
        "enddatetime": "20260102T00:00-0000",
        "resultformat": "6",
        "queryname": "PRC_LMP",
        "node": "N",
    }
    assert sleeps == []


def test_oasis_chunk_treats_an_xml_member_as_an_error_and_retries_four_times(session, sleeps):
    error = _zip("error.xml", b"<m:ERR_CODE>1015</m:ERR_CODE>")
    session.responses = [FakeResponse(error)] * 4
    with pytest.raises(RuntimeError, match=r"OASIS request failed after retries.*error document"):
        est._oasis_chunk({"queryname": "PRC_LMP"}, date(2026, 1, 1), date(2026, 1, 2))
    assert len(session.calls) == 4
    assert sleeps == [10, 20, 30]


def test_oasis_chunk_recovers_on_a_later_attempt(session, sleeps):
    good = FakeResponse(_zip("r.csv", _lmp_csv(date(2026, 1, 1), date(2026, 1, 2))))
    session.responses = [FakeResponse(status=503), good]
    out = est._oasis_chunk({"queryname": "PRC_LMP"}, date(2026, 1, 1), date(2026, 1, 2))
    assert len(out) == 48 and sleeps == [10]


# --- _fetch_oasis_cached --------------------------------------------------------------------


def _write_cache(path, end_exclusive: date, start: date = date(2026, 1, 1)):
    idx = pd.date_range(f"{start}", f"{end_exclusive}", freq="h", tz="UTC", inclusive="left")
    est._save_cache(pd.DataFrame({"lmp": 1.0, "mcc": 0.0}, index=idx), path)


def test_fetch_oasis_cached_resumes_from_the_cache_end_and_ignores_start(session, sleeps, tmp_path):
    cache = tmp_path / "lmp_N.csv"
    _write_cache(cache, date(2026, 1, 11))  # last row 2026-01-10 23:00 UTC
    session.responses = _oasis_server
    for start in (date(2025, 12, 1), date(2026, 2, 1)):  # earlier or later: both ignored
        session.calls.clear()
        sleeps.clear()
        out = est._fetch_oasis_cached(
            cache, {"queryname": "PRC_LMP"}, est._parse_oasis_lmp, start, date(2026, 3, 1), "lmp"
        )
        assert [c["params"]["startdatetime"] for c in session.calls] == [
            "20260111T00:00-0000",
            "20260205T00:00-0000",
        ]
        assert [c["params"]["enddatetime"] for c in session.calls] == [
            "20260205T00:00-0000",
            "20260301T00:00-0000",
        ]
        assert sleeps == [est.OASIS_SLEEP_SECONDS]  # between the chunks, none after the last
        assert out.index[0] == pd.Timestamp("2026-01-01", tz="UTC")
        assert out.index[-1] == pd.Timestamp("2026-02-28 23:00", tz="UTC")
        assert out.index.is_unique and out.index.is_monotonic_increasing
        _write_cache(cache, date(2026, 1, 11))


def test_fetch_oasis_cached_chunks_by_25_days(session, sleeps, tmp_path):
    cache = tmp_path / "lmp_N.csv"
    session.responses = _oasis_server
    days = 60
    out = est._fetch_oasis_cached(
        cache,
        {},
        est._parse_oasis_lmp,
        date(2026, 1, 1),
        date(2026, 1, 1) + timedelta(days=days),
        "lmp",
    )
    n = math.ceil(days / est.OASIS_CHUNK_DAYS)
    assert len(session.calls) == n == 3
    assert sleeps == [5, 5]
    assert len(out) == days * 24
    assert cache.read_bytes().startswith(b"ts_utc,lmp,mcc\n")


def test_fetch_oasis_cached_makes_no_request_when_the_cache_covers_the_window(
    session, sleeps, tmp_path, capsys
):
    cache = tmp_path / "lmp_N.csv"
    _write_cache(cache, date(2026, 3, 1))
    before = cache.read_bytes()
    out = est._fetch_oasis_cached(
        cache, {}, est._parse_oasis_lmp, date(2026, 1, 1), date(2026, 3, 1), "lmp"
    )
    assert session.calls == [] and sleeps == []
    assert len(out) == 59 * 24 and cache.read_bytes() == before
    assert "[lmp] cache already covers through 2026-02-28 23:00 UTC" in capsys.readouterr().out


# --- fetch_outages ---------------------------------------------------------------------------


def _workbook(rows) -> bytes:
    wb = openpyxl.Workbook()
    ws = wb.active
    for _ in range(8):  # the report's eight title rows above the header
        ws.append(["Curtailed and Non-Operational Generators"])
    ws.append(
        [
            "Resource ID",
            "Resource Name",
            "Outage Type",
            "Capacity (MW)",
            "Curtailed (MW)",
            "Zone",
            "BA",
        ]
    )
    for row in rows:
        ws.append(row)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


OUTAGE_ROWS = [
    ("R1", "Plant 1", "Forced", 200, 100, "SP15", "CISO"),
    ("R2", "Plant 2", "Planned", 300, 50, "SP15", "CISO"),
    ("R3", "Plant 3", "Planned/Forced", 100, 20, "NP15", " ciso "),
    ("R4", "Plant 4", "Forced", 999, 999, "", "BPA"),
    ("R5", "Plant 5", "Planned", 50, "n/a", "SP15", "CISO"),
]


def test_fetch_outages_parses_the_workbook_and_skips_a_missing_day(
    session, sleeps, tmp_path, capsys
):
    book = _workbook(OUTAGE_ROWS)

    def server(url, params):
        if "20260105" in url or "jan-05-2026" in url:
            return FakeResponse(status=404)
        return FakeResponse(book)

    session.responses = server
    out = est.fetch_outages(date(2026, 1, 4), date(2026, 1, 7), tmp_path)
    assert out.index.tolist() == [
        pd.Timestamp("2026-01-04", tz="UTC"),
        pd.Timestamp("2026-01-06", tz="UTC"),
    ]
    assert out["outage_mw"].tolist() == [170.0, 170.0]
    assert out["outage_forced_mw"].tolist() == [120.0, 120.0]
    urls = [c["url"] for c in session.calls]
    assert urls[:3] == [
        est.OUTAGE_URL.format(slug="20260104"),
        est.OUTAGE_URL.format(slug="20260105"),
        est.OUTAGE_URL.format(slug="jan-05-2026"),
    ]
    assert all(c["timeout"] == 60 for c in session.calls)
    assert sleeps == [1.2, 1.2, 1.2]
    assert "[outage] 1 missing report days" in capsys.readouterr().out
    cached = est._load_cache(tmp_path / "outages_daily.csv")
    assert cached.equals(out)


def test_fetch_outages_resumes_after_the_cached_day(session, sleeps, tmp_path):
    est._save_cache(
        pd.DataFrame(
            {"outage_mw": [1.0], "outage_forced_mw": [0.0]},
            index=pd.DatetimeIndex([pd.Timestamp("2026-01-05", tz="UTC")], name="ts_utc"),
        ),
        tmp_path / "outages_daily.csv",
    )
    session.responses = lambda url, params: FakeResponse(_workbook(OUTAGE_ROWS))
    out = est.fetch_outages(date(2025, 12, 1), date(2026, 1, 7), tmp_path)
    assert [c["url"] for c in session.calls] == [est.OUTAGE_URL.format(slug="20260106")]
    assert out["outage_mw"].tolist() == [1.0, 170.0]


def test_fetch_outages_fails_when_nothing_was_ever_fetched(session, sleeps, tmp_path):
    session.responses = lambda url, params: FakeResponse(status=404)
    with pytest.raises(RuntimeError, match="No outage reports could be fetched"):
        est.fetch_outages(date(2026, 1, 4), date(2026, 1, 5), tmp_path)


# --- Open-Meteo ------------------------------------------------------------------------------


def _openmeteo_body(start: date, end_inclusive: date, hourly_vars):
    hours = pd.date_range(
        f"{start}", f"{end_inclusive + timedelta(days=1)}", freq="h", tz="UTC", inclusive="left"
    )
    times = [ts.strftime("%Y-%m-%dT%H:%M") for ts in hours]
    body = []
    for i, _site in enumerate(est._all_sites()):
        body.append(
            {
                "hourly": {
                    "time": times,
                    **{v: [float(i * 100 + j) for j in range(len(times))] for v in hourly_vars},
                }
            }
        )
    return body


def test_openmeteo_request_lays_columns_out_site_major(session, sleeps):
    session.responses = [
        FakeResponse(json_body=_openmeteo_body(date(2026, 1, 1), date(2026, 1, 1), est.HOURLY_VARS))
    ]
    out = est._openmeteo_request("https://api.open-meteo.com/v1/forecast", {"forecast_days": 1})
    sites = [n for n, *_ in est._all_sites()]
    assert list(out.columns) == [f"{v}__{n}" for n in sites for v in est.HOURLY_VARS]
    assert len(out) == 24 and str(out.index.tz) == "UTC"
    assert out[f"wind_speed_10m__{sites[1]}"].iloc[3] == 103.0
    params = session.calls[0]["params"]
    assert params["latitude"].split(",")[0] == "34.0500" and params["timezone"] == "UTC"
    assert params["wind_speed_unit"] == "ms" and params["hourly"] == ",".join(est.HOURLY_VARS)
    assert params["forecast_days"] == 1 and session.calls[0]["timeout"] == 120


def test_openmeteo_request_retries_after_a_429(session, sleeps):
    good = FakeResponse(
        json_body=_openmeteo_body(date(2026, 1, 1), date(2026, 1, 1), est.HOURLY_VARS)
    )
    session.responses = [FakeResponse(status=429), good]
    out = est._openmeteo_request("https://api.open-meteo.com/v1/forecast", {"forecast_days": 1})
    assert len(session.calls) == 2 and sleeps == [5]
    assert len(out) == 24


def test_openmeteo_request_gives_up_after_four_attempts(session, sleeps):
    session.responses = [FakeResponse(status=500)] * 4
    with pytest.raises(RuntimeError, match="Open-Meteo request failed after retries"):
        est._openmeteo_request("https://api.open-meteo.com/v1/forecast", {})
    assert sleeps == [5, 10, 15]


def test_fetch_openmeteo_cached_fetches_only_past_the_cache_end(session, sleeps, tmp_path, capsys):
    cache = tmp_path / "weather_history.csv"
    first = est._openmeteo_request  # the real request function, driven by the fake session
    session.responses = [
        FakeResponse(json_body=_openmeteo_body(date(2026, 1, 1), date(2026, 1, 7), est.HOURLY_VARS))
    ]
    est._save_cache(first("https://x", {}), cache)
    existing = est._load_cache(cache)
    assert existing.index[-1] == pd.Timestamp("2026-01-07 23:00", tz="UTC")
    session.calls.clear()

    def server(url, params):
        return FakeResponse(
            json_body=_openmeteo_body(
                date.fromisoformat(params["start_date"]),
                date.fromisoformat(params["end_date"]),
                est.HOURLY_VARS,
            )
        )

    session.responses = server
    out = est._fetch_openmeteo_cached(
        cache, "https://archive", est.HOURLY_VARS, date(2026, 1, 1), date(2026, 1, 21), 7, "wx"
    )
    windows = [(c["params"]["start_date"], c["params"]["end_date"]) for c in session.calls]
    assert windows == [("2026-01-08", "2026-01-14"), ("2026-01-15", "2026-01-20")]
    assert sleeps == [1]
    assert len(out) == 20 * 24 and out.index.is_unique and out.index.is_monotonic_increasing
    assert out.iloc[:168].equals(existing)
    assert est._load_cache(cache).equals(out)
    assert "[wx] Open-Meteo 2026-01-08 -> 2026-01-15" in capsys.readouterr().out


def test_fetch_weather_forecast_requests_the_live_api_with_the_lead_window(session, sleeps):
    session.responses = [
        FakeResponse(json_body=_openmeteo_body(date(2026, 1, 1), date(2026, 1, 7), est.HOURLY_VARS))
    ]
    out = est.fetch_weather_forecast(forecast_days=5, past_days=2)
    call = session.calls[0]
    assert call["url"] == "https://api.open-meteo.com/v1/forecast"
    assert call["params"]["forecast_days"] == 5 and call["params"]["past_days"] == 2
    assert call["params"]["hourly"] == ",".join(est.HOURLY_VARS)
    assert out.shape == (7 * 24, 55)


def test_fetch_weather_prevrun_writes_the_lead_suffixed_cache(session, sleeps, tmp_path):
    def server(url, params):
        return FakeResponse(
            json_body=_openmeteo_body(
                date.fromisoformat(params["start_date"]),
                date.fromisoformat(params["end_date"]),
                est.PREVRUN_VARS,
            )
        )

    session.responses = server
    out = est.fetch_weather_prevrun(date(2026, 1, 1), date(2026, 4, 1), tmp_path)
    assert [c["url"] for c in session.calls] == [
        "https://previous-runs-api.open-meteo.com/v1/forecast"
    ] * 2
    assert [(c["params"]["start_date"], c["params"]["end_date"]) for c in session.calls] == [
        ("2026-01-01", "2026-03-16"),
        ("2026-03-17", "2026-03-31"),
    ]
    assert session.calls[0]["params"]["hourly"] == ",".join(est.PREVRUN_VARS)
    sites = [n for n, *_ in est._all_sites()]
    assert list(out.columns) == [f"{v}__{n}" for n in sites for v in est.PREVRUN_VARS]
    assert out.shape == (90 * 24, 385)
    cached = est._load_cache(tmp_path / "weather_prevrun.csv")
    assert cached.equals(out)
    assert est.select_issue_vintage(cached, 1).shape == (90 * 24, 55)
