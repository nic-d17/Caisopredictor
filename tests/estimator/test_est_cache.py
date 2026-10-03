"""The cache format is stable under a read-and-write round trip: every committed cache,
loaded with `_load_cache` and saved with `_save_cache` into a temp directory, reproduces its
own bytes. Production rewrites each cache in full on every extension, so this is what makes
its daily commits look like appends. The previous-runs cache is 36 MB and takes a few
seconds; it stays in the set because it is the one rewritten every day."""

import pandas as pd
import pytest
from est_harness import REPO_ROOT

import caiso_dam_estimator as est

CACHES = [
    "lmp_TH_SP15_GEN-APND.csv",
    "gas_socal_citygate.csv",
    "ghg_allowance.csv",
    "load_fc_2da.csv",
    "ren_fc_dam_SP15.csv",
    "outages_daily.csv",
    "weather_histfcst.csv",
    "weather_history.csv",
    "weather_prevrun.csv",
]


@pytest.mark.parametrize("name", CACHES)
def test_load_then_save_reproduces_the_committed_cache(name, tmp_path):
    source = REPO_ROOT / "data" / name
    frame = est._load_cache(source)
    assert str(frame.index.tz) == "UTC" and frame.index.name == "ts_utc"
    assert frame.index.is_monotonic_increasing
    est._save_cache(frame, tmp_path / name)
    assert (tmp_path / name).read_bytes() == source.read_bytes()


def test_a_weather_snapshot_round_trips_too(tmp_path):
    source = sorted((REPO_ROOT / "data" / "wx_snapshots").glob("wx_*.csv"))[-1]
    est._save_cache(est._load_cache(source), tmp_path / source.name)
    assert (tmp_path / source.name).read_bytes() == source.read_bytes()


def test_load_cache_is_the_public_alias_and_returns_none_when_absent(tmp_path):
    assert est.load_cache(tmp_path / "missing.csv") is None
    assert est._load_cache(tmp_path / "missing.csv") is None
    idx = pd.DatetimeIndex(
        [pd.Timestamp("2026-01-01 01:00", tz="UTC"), pd.Timestamp("2026-01-01 00:00", tz="UTC")]
    )
    est._save_cache(pd.DataFrame({"v": [2.0, 1.0]}, index=idx), tmp_path / "v.csv")
    loaded = est.load_cache(tmp_path / "v.csv")
    assert loaded["v"].tolist() == [1.0, 2.0]  # sorted on load
    assert (tmp_path / "v.csv").read_text().splitlines()[0] == "ts_utc,v"
