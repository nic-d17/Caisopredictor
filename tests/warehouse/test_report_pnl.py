"""The storage and trading rows of `marts.rpt_published_metrics` on real data: the PnL headline
rows exist with a value and a baseline on both builds, an `always_supply` history row can be a
headline only when its settled days cover the window and none is provisional, the per-kW-year
figure is published on full calendar years alone, and the model stays a model (under 200 lines).
Every assertion is a property of the build it runs on."""

import pytest

from caiso_platform.paths import REPO_ROOT
from caiso_platform.seeds import read_seed

pytestmark = pytest.mark.warehouse

BOTH_BUILDS = pytest.mark.parametrize("fixture", ["warehouse", "warehouse_steady"])
MODEL_FILE = (
    REPO_ROOT / "warehouse" / "models" / "marts" / "reporting" / "rpt_published_metrics.sql"
)
PNL_SECTIONS = ("storage", "trading")
WINDOW_COLUMNS = ["window_id", "n_days", "n_days_in_window", "first_date", "last_date"]


def _metrics(build, where: str):
    sql = f"select * from marts.rpt_published_metrics where {where} order by metric_id"
    return build.query(sql)


@BOTH_BUILDS
def test_pnl_headline_rows_exist_with_a_value_and_a_baseline(request, fixture):
    build = request.getfixturevalue(fixture)
    seed = read_seed("headline_metrics")
    expected = sorted(m for m in seed["metric_id"] if m.split(".")[0] in PNL_SECTIONS)
    assert expected, "the headline seed names no storage or trading row"
    rows = _metrics(build, "is_headline and section in ('storage', 'trading')")
    assert rows["metric_id"].tolist() == expected
    assert rows["value"].notna().all()
    assert rows["baseline_value"].notna().all(), "every PnL headline is read against a baseline"
    assert rows["baseline_label"].notna().all()
    assert (rows["n_days_provisional"] == 0).all()
    assert rows[WINDOW_COLUMNS].notna().all().all()
    assert (rows["n_days"] >= 1).all()
    # Both books in the block: the storage book of record against yesterday's prices and the
    # trading book of record's selection with its t-statistic.
    ids = set(rows["metric_id"])
    assert any(i.startswith("storage.") and i.endswith(".capture_vs_perfect") for i in ids)
    assert any(i.startswith("trading.band_fade_k100.") and i.endswith(".selection") for i in ids)
    assert any(
        i.startswith("trading.band_fade_k100.") and i.endswith(".t_stat_selection") for i in ids
    )


@BOTH_BUILDS
def test_always_supply_history_rows_are_headlines_only_when_featured(request, fixture):
    """A `cy*` row of `always_supply` is a headline only when its settled days cover at least
    98% of the window and no day is provisional; otherwise it is published with its real span
    and stays off the README block."""
    build = request.getfixturevalue(fixture)
    rows = _metrics(build, "metric_id like 'trading.always_supply.%' and window_id like 'cy%'")
    assert len(rows) > 0
    featured = (rows["n_days"] >= 0.98 * rows["n_days_in_window"]) & (
        rows["n_days_provisional"] == 0
    )
    assert not (rows["is_headline"] & ~featured).any()
    short = rows[~featured]
    assert (short["n_days"] < short["n_days_in_window"]).all()
    assert short[["first_date", "last_date"]].notna().all().all()


@BOTH_BUILDS
def test_usd_per_kw_year_is_published_on_full_calendar_years_only(request, fixture):
    build = request.getfixturevalue(fixture)
    rows = _metrics(build, "metric_id like 'storage.%.usd_per_kw_year'")
    assert len(rows) > 0
    assert set(rows["window_id"]) == {"cy2024", "cy2025"}
    windows = build.query(
        "select window_id from marts.dim_window_day where is_full_calendar_year group by 1"
    )
    assert set(rows["window_id"]) <= set(windows["window_id"])
    assert (rows["n_days"] >= 0.98 * rows["n_days_in_window"]).all()


@BOTH_BUILDS
def test_every_pnl_row_carries_its_window_and_resolves_its_baseline(request, fixture):
    build = request.getfixturevalue(fixture)
    rows = _metrics(build, "section in ('storage', 'trading')")
    assert len(rows) > 0
    assert rows["value"].notna().all()
    assert rows[WINDOW_COLUMNS].notna().all().all()
    assert (rows["baseline_label"].isna() == rows["baseline_value"].isna()).all()
    # a strategy baseline is the same measure of the peer on the same window: the peer's own row
    # carries that value as its metric
    prefix = "storage.bess_sp15_100mw_4h."
    model = rows[rows["metric_id"] == prefix + "model_p50.oos_all.capture_vs_perfect"]
    peer = rows[rows["metric_id"] == prefix + "naive_recent.oos_all.capture_vs_perfect"]
    assert len(model) == 1 and len(peer) == 1
    assert model["baseline_value"].iloc[0] == pytest.approx(peer["value"].iloc[0], abs=1e-9)
    assert model["n_days"].iloc[0] == peer["n_days"].iloc[0]


def test_the_published_metrics_model_stays_under_200_lines():
    assert len(MODEL_FILE.read_text().splitlines()) < 200
