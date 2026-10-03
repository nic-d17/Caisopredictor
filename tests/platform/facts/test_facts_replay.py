"""The replay fact step on the committed caches and bundles: the forecaster's own CLI is run for
every horizon, and the landed rows map to the UTC instants whose price they were scored
against. About 30 seconds: seven replays at one thread."""

import dataclasses
from datetime import date

import pandas as pd
import pytest

from caiso_platform import estimator_api
from caiso_platform.facts import forecasts, replay
from caiso_platform.io import read_parquet
from caiso_platform.paths import default_context

REPLAY_COLUMNS = "date he_pt p10 p50 p90 p50_before actual naive naive_weekly in_sample".split()


@pytest.fixture(scope="module")
def replayed(tmp_path_factory):
    tmp = tmp_path_factory.mktemp("replay")
    ctx = dataclasses.replace(default_context(), derived_dir=tmp / "derived")
    (ctx.derived_dir / "replay").mkdir(parents=True)
    stale = ctx.derived_dir / "replay" / "replay_k1_2025-01-01_2025-01-31.csv"
    stale.write_text("date,he_pt\n")
    results = replay.build(ctx)
    assert not stale.exists(), "a stale replay file must not survive a rebuild"
    forecasts.land_replay(ctx)
    return ctx, results


def test_replay_runs_every_horizon_over_the_pinned_window(replayed):
    ctx, results = replayed
    end = replay.last_price_day(ctx)
    assert [r.table for r in results] == [f"replay_k{k}" for k in replay.REPLAY_HORIZONS]
    assert replay.REPLAY_START == date(2026, 3, 1)
    for r in results:
        assert r.path.endswith(f"_{replay.REPLAY_START}_{end}.csv") and r.rows > 0
        assert list(pd.read_csv(r.path, nrows=1).columns) == REPLAY_COLUMNS


def test_every_landed_replay_row_maps_to_the_instant_of_its_actual(replayed):
    ctx, _ = replayed
    landed = read_parquet("replay_forecasts", ctx)
    assert set(landed["horizon_days"]) == set(replay.REPLAY_HORIZONS)
    assert landed["ts_utc"].notna().all() and landed["hour_seq"].notna().all()
    lmp = estimator_api.load_cache(ctx.data_dir / f"lmp_{ctx.node}.csv")["lmp"]
    at_instant = landed["ts_utc"].map(lmp)
    assert at_instant.notna().all()
    pd.testing.assert_series_equal(at_instant, landed["actual"], check_names=False)
    # The key of the landed table, and the completeness flag on the partial days the
    # forecaster leaves behind when features are missing.
    assert not landed.duplicated(["horizon_days", "target_date", "row_in_day"]).any()
    assert not landed.duplicated(["horizon_days", "ts_utc"]).any()
    per_day = landed.groupby(["horizon_days", "target_date"]).agg(
        n=("row_in_day", "size"),
        expected=("expected_hours", "first"),
        complete=("is_complete_day", "first"),
    )
    assert ((per_day["n"] == per_day["expected"]) == per_day["complete"]).all()
    assert (~per_day["complete"]).sum() > 0, "the last replay day is partial by construction"
