"""The FMM parser on a real payload, the chunking helper and the OASIS throttle.

The fixture `fixtures/prc_rtpd_lmp_four_hours.csv` is an OASIS `PRC_RTPD_LMP` version 3 payload
for the SP15 hub trimmed to four hours (16 intervals, five component rows each), in the file's
own row order: grouped by component, interval 1 of every hour first, not time-sorted."""

from datetime import date
from itertools import pairwise
from pathlib import Path

import pandas as pd
import pytest

from caiso_platform.ingest import fmm
from caiso_platform.ingest.core import OasisThrottle, chunk_windows

FIXTURE = Path(__file__).parent / "fixtures" / "prc_rtpd_lmp_four_hours.csv"


@pytest.fixture
def payload() -> pd.DataFrame:
    return pd.read_csv(FIXTURE)


def test_parse_pivots_five_components_per_interval_and_sorts(payload):
    rows, quarantined = fmm.parse_fmm(payload)
    assert list(rows.columns) == ["ts_utc", "lmp", "mce", "mcc", "mcl", "mghg"]
    assert len(rows) == 16 and quarantined.empty
    assert rows["ts_utc"].is_monotonic_increasing and rows["ts_utc"].is_unique
    assert rows["ts_utc"].iloc[0] == "2026-10-02 07:00:00+00:00"
    assert rows["ts_utc"].iloc[-1] == "2026-10-02 10:45:00+00:00"
    first = rows.iloc[0]
    assert first["lmp"] == pytest.approx(47.28778)
    assert first["mghg"] == pytest.approx(11.97)
    assert "PRC" in payload.columns  # the value column of this report


def test_component_identity_holds_on_the_fixture(payload):
    rows, _ = fmm.parse_fmm(payload)
    residual = (rows["lmp"] - rows[["mce", "mcc", "mcl", "mghg"]].sum(axis=1)).abs()
    assert residual.max() <= fmm.IDENTITY_TOLERANCE


def test_missing_component_quarantines_that_interval_and_keeps_the_rest(payload):
    drop = (payload["INTERVALSTARTTIME_GMT"] == "2026-10-02T08:15:00-00:00") & (
        payload["LMP_TYPE"] == "MCL"
    )
    rows, quarantined = fmm.parse_fmm(payload[~drop])
    assert len(rows) == 15
    assert list(quarantined["ts_utc"]) == ["2026-10-02 08:15:00+00:00"]
    assert quarantined["reason"].iloc[0] == "missing component(s): mcl"
    assert "2026-10-02 08:15:00+00:00" not in set(rows["ts_utc"])


def test_failing_identity_is_quarantined(payload):
    broken = payload.copy()
    hit = (broken["INTERVALSTARTTIME_GMT"] == "2026-10-02T09:30:00-00:00") & (
        broken["LMP_TYPE"] == "LMP"
    )
    broken.loc[hit, "PRC"] = broken.loc[hit, "PRC"].astype(float) + 0.5
    rows, quarantined = fmm.parse_fmm(broken)
    assert len(rows) == 15
    assert list(quarantined["ts_utc"]) == ["2026-10-02 09:30:00+00:00"]
    assert quarantined["reason"].iloc[0].startswith("identity off by 0.5")


def test_value_column_may_be_called_value_or_mw(payload):
    for name in ("VALUE", "MW"):
        renamed = payload.rename(columns={"PRC": name})
        rows, _ = fmm.parse_fmm(renamed)
        assert len(rows) == 16


def test_parse_refuses_a_payload_without_the_interval_column(payload):
    with pytest.raises(ValueError, match="unexpected OASIS columns"):
        fmm.parse_fmm(payload.drop(columns=["INTERVALSTARTTIME_GMT"]))


def test_fetch_window_carries_the_quarantine_with_the_rows(payload):
    seen = []

    def chunk(params, a, b):
        seen.append((params, a, b))
        return payload.drop(payload.index[payload["LMP_TYPE"].eq("MGHG").to_numpy().argmax()])

    rows = fmm.fetch_window(
        date(2026, 10, 2), date(2026, 10, 3), node="TH_SP15_GEN-APND", chunk=chunk
    )
    assert seen[0][0] == {**fmm.FMM_PARAMS, "node": "TH_SP15_GEN-APND"}
    assert len(rows) == 15
    assert list(fmm.quarantine_of(rows)["reason"]) == ["missing component(s): mghg"]
    assert fmm.quarantine_of(pd.DataFrame({"ts_utc": []})).empty


def test_chunk_windows_are_half_open_and_cover_the_range():
    windows = chunk_windows(date(2026, 1, 1), date(2026, 3, 1), 25)
    assert windows[0] == (date(2026, 1, 1), date(2026, 1, 26))
    assert windows[-1] == (date(2026, 2, 20), date(2026, 3, 1))  # the last one is short
    assert all(b == next_a for (_, b), (next_a, _) in pairwise(windows))
    assert sum((b - a).days for a, b in windows) == 59
    assert chunk_windows(date(2026, 1, 1), date(2026, 1, 1), 25) == []
    with pytest.raises(ValueError):
        chunk_windows(date(2026, 1, 1), date(2026, 1, 2), 0)


def test_throttle_spaces_consecutive_calls_by_five_seconds():
    clock = {"t": 100.0}
    slept = []

    def sleep(seconds):
        slept.append(seconds)
        clock["t"] += seconds

    throttle = OasisThrottle(5, clock=lambda: clock["t"], sleep=sleep)
    throttle.wait()  # nothing marked yet: no sleep
    throttle.mark()
    clock["t"] += 1.0
    throttle.wait()
    assert slept == [pytest.approx(4.0)]
    throttle.mark()
    clock["t"] += 6.0
    throttle.wait()  # enough time has passed
    assert len(slept) == 1
    throttle.mark()
    override = []
    throttle.wait(sleep=override.append)
    assert override == [pytest.approx(5.0)] and len(slept) == 1
