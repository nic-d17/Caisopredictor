"""`_emit_forecast` around the bid deadline (10:00 PT on the day before delivery), with the
clock frozen the way the frozen driver freezes it (the pandas proxy patched into every
loaded forecaster module, restored afterwards). A forecast issued before the deadline is
the scorecard's evidence and is never overwritten: a later run goes to a `.reissue-<stamp>Z`
file. A file issued after the deadline is overwritten. The CSV is written before the PNG,
so a plotting failure never costs the issue."""

import numpy as np
import pandas as pd
import pytest
from est_frozen_driver import FrozenContext, _clock_proxy
from est_harness import estimator_modules, patch_everywhere

import caiso_dam_estimator as est

NODE = "TH_SP15_GEN-APND"
PNG_MAGIC = b"\x89PNG\r\n\x1a\n"


@pytest.fixture
def clock():
    """clock(iso) freezes `pd.Timestamp.now()` inside the forecaster at that instant."""
    saved = []

    def freeze(now_iso: str) -> None:
        modules = estimator_modules(est)
        if not saved:
            saved.extend((m, vars(m)["pd"]) for m in modules if "pd" in vars(m))
        hit = patch_everywhere("pd", _clock_proxy(FrozenContext(now_iso, None, est)), modules)
        assert hit >= 1

    yield freeze
    for module, original in saved:
        module.pd = original


def _estimate(target: str) -> pd.DataFrame:
    start = pd.Timestamp(target, tz=est.LA_TZ)
    end = pd.Timestamp(pd.Timestamp(target) + pd.Timedelta(days=1), tz=est.LA_TZ)
    idx = pd.date_range(start, end, freq="h", inclusive="left").tz_convert("UTC")
    p50 = np.linspace(20.0, 80.0, len(idx))
    return pd.DataFrame({"p10": p50 - 5.123, "p50": p50, "p90": p50 + 5.456}, index=idx)


def test_pre_deadline_issue_is_kept_and_a_later_run_becomes_a_reissue(clock, tmp_path):
    target = "2026-07-08"  # deadline 2026-07-07 10:00 PT = 17:00 UTC
    clock("2026-07-07T16:40:00+00:00")
    est._emit_forecast(
        _estimate(target), NODE, pd.Timestamp(target).date(), tmp_path, "fcst@2026-04-05+wf"
    )
    first = tmp_path / f"dam_{NODE}_{target}.csv"
    first_bytes = first.read_bytes()
    issued = pd.read_csv(first)
    assert list(issued.columns) == [
        "interval_start_pt",
        "he_pt",
        "p10",
        "p50",
        "p90",
        "issued_at_utc",
        "model_gen",
    ]
    assert issued["issued_at_utc"].iloc[0] == "2026-07-07T16:40:00+00:00"
    assert issued["he_pt"].tolist() == list(range(1, 25))
    assert issued["p10"].iloc[0] == round(20.0 - 5.123, 2)
    assert (tmp_path / f"dam_{NODE}_{target}.png").read_bytes()[:8] == PNG_MAGIC

    clock("2026-07-07T20:00:00+00:00")
    est._emit_forecast(
        _estimate(target), NODE, pd.Timestamp(target).date(), tmp_path, "fcst@2026-04-05+wf"
    )
    assert first.read_bytes() == first_bytes
    reissue = tmp_path / f"dam_{NODE}_{target}.reissue-20260707T2000Z.csv"
    assert (
        reissue.is_file()
        and (tmp_path / f"dam_{NODE}_{target}.reissue-20260707T2000Z.png").is_file()
    )
    assert pd.read_csv(reissue)["issued_at_utc"].iloc[0] == "2026-07-07T20:00:00+00:00"
    assert sorted(p.name for p in tmp_path.iterdir()) == [
        f"dam_{NODE}_{target}.csv",
        f"dam_{NODE}_{target}.png",
        f"dam_{NODE}_{target}.reissue-20260707T2000Z.csv",
        f"dam_{NODE}_{target}.reissue-20260707T2000Z.png",
    ]


def test_post_deadline_issue_is_overwritten(clock, tmp_path):
    target = "2026-07-08"
    clock("2026-07-07T20:00:00+00:00")
    est._emit_forecast(_estimate(target), NODE, pd.Timestamp(target).date(), tmp_path, "g")
    clock("2026-07-07T21:00:00+00:00")
    est._emit_forecast(_estimate(target), NODE, pd.Timestamp(target).date(), tmp_path, "g")
    assert sorted(p.name for p in tmp_path.iterdir()) == [
        f"dam_{NODE}_{target}.csv",
        f"dam_{NODE}_{target}.png",
    ]
    assert (
        pd.read_csv(tmp_path / f"dam_{NODE}_{target}.csv")["issued_at_utc"].iloc[0]
        == "2026-07-07T21:00:00+00:00"
    )


def test_a_file_without_provenance_is_kept_like_a_pre_deadline_issue(clock, tmp_path):
    target = "2026-07-08"
    legacy = tmp_path / f"dam_{NODE}_{target}.csv"
    legacy.write_text("interval_start_pt,he_pt,p10,p50,p90\n2026-07-08 00:00,1,1,2,3\n")
    clock("2026-07-07T20:00:00+00:00")
    est._emit_forecast(_estimate(target), NODE, pd.Timestamp(target).date(), tmp_path, "g")
    assert legacy.read_text().startswith("interval_start_pt,he_pt,p10,p50,p90\n2026-07-08 00:00")
    assert (tmp_path / f"dam_{NODE}_{target}.reissue-20260707T2000Z.csv").is_file()


def test_csv_is_written_before_the_png(clock, tmp_path, monkeypatch):
    import matplotlib.pyplot

    target = "2026-07-08"
    clock("2026-07-07T16:40:00+00:00")
    est._emit_forecast(_estimate(target), NODE, pd.Timestamp(target).date(), tmp_path, "g")
    csv, png = tmp_path / f"dam_{NODE}_{target}.csv", tmp_path / f"dam_{NODE}_{target}.png"
    assert csv.stat().st_mtime_ns < png.stat().st_mtime_ns

    def no_figure(*args, **kwargs):
        raise RuntimeError("no display")

    monkeypatch.setattr(matplotlib.pyplot, "subplots", no_figure)
    other = tmp_path / "other"
    with pytest.raises(RuntimeError, match="no display"):
        est._emit_forecast(_estimate(target), NODE, pd.Timestamp(target).date(), other, "g")
    assert (other / f"dam_{NODE}_{target}.csv").is_file()
    assert not (other / f"dam_{NODE}_{target}.png").exists()


def test_fall_back_day_has_25_rows_with_hour_ending_2_twice(clock, tmp_path):
    target = "2025-11-02"
    clock("2025-11-01T16:40:00+00:00")
    table = est._emit_forecast(_estimate(target), NODE, pd.Timestamp(target).date(), tmp_path, "g")
    assert len(table) == 25
    assert table["he_pt"].tolist() == [1, 2, 2, *range(3, 25)]
    written = pd.read_csv(tmp_path / f"dam_{NODE}_{target}.csv")
    assert written["interval_start_pt"].tolist()[:3] == [
        "2025-11-02 00:00",
        "2025-11-02 01:00",
        "2025-11-02 01:00",
    ]
