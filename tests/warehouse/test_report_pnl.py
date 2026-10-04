"""The storage and trading rows of `marts.rpt_published_metrics` on real data: the PnL headline
rows exist with a value, and a baseline exactly when the catalog names one, on both builds; a
baseline strategy is never read against itself and the rows that carry nothing by construction
(zero, one, or a copy of another row) are not published; an `always_supply` history row can be a
headline only when its settled days cover
the window and none is provisional; the per-kW-year figure is published on full calendar years
alone; the live delivery days the README names are the days the live rows rest on; and the
model stays a model (under 200 lines). Every assertion is a property of the build it runs on."""

import re
from datetime import date, timedelta

import pytest

from caiso_platform.paths import REPO_ROOT
from caiso_platform.seeds import read_seed

pytestmark = pytest.mark.warehouse

BOTH_BUILDS = pytest.mark.parametrize("fixture", ["warehouse", "warehouse_steady"])
MODEL_FILE = (
    REPO_ROOT / "warehouse" / "models" / "marts" / "reporting" / "rpt_published_metrics.sql"
)
README = REPO_ROOT / "README.md"
LIVE_WINDOW = "live_2026q3"
DATE_RANGE = re.compile(r"(\d{4}-\d{2}-\d{2}) to (\d{4}-\d{2}-\d{2})")
PNL_SECTIONS = ("storage", "trading")
WINDOW_COLUMNS = ["window_id", "n_days", "n_days_in_window", "first_date", "last_date"]
# By construction for a price taker that bids every hour: no selection, no hour pattern of its
# own, no demand side, and a flat premium equal to its gross PnL.
ALWAYS_SUPPLY_UNPUBLISHED = (
    "selection",
    "t_stat_selection",
    "hour_shape",
    "demand_hours",
    "premium_flat",
)


def _metrics(build, where: str):
    sql = f"select * from marts.rpt_published_metrics where {where} order by metric_id"
    return build.query(sql)


def _strategy_of(metric_id: str, strategies: set[str]) -> str | None:
    return next((p for p in metric_id.split(".") if p in strategies), None)


def _readme_live_days() -> list[str]:
    """The delivery days the README's forecast-skill paragraph names, "A to B" read as every
    day from A to B."""
    text = README.read_text()
    start = text.index("**Forecast skill.**")
    paragraph = text[start : text.index("\n\n", start)]
    days: set[str] = set()
    for first, last in DATE_RANGE.findall(paragraph):
        d = date.fromisoformat(first)
        while d <= date.fromisoformat(last):
            days.add(d.isoformat())
            d += timedelta(days=1)
    days |= set(re.findall(r"\d{4}-\d{2}-\d{2}", DATE_RANGE.sub(" ", paragraph)))
    return sorted(days)


@BOTH_BUILDS
def test_the_live_days_the_readme_names_are_the_days_the_live_rows_rest_on(request, fixture):
    """The README names the delivery days of the live record. Inside the live window they are
    the settled live position-days of the storage and the trading book of record, and the days
    of the one-day-ahead live forecast that the skill rows score."""
    build = request.getfixturevalue(fixture)
    windows = read_seed("evaluation_windows").set_index("window_id")
    start, end = (str(windows.loc[LIVE_WINDOW, c])[:10] for c in ("start_date", "end_date"))
    named = _readme_live_days()
    assert named
    in_window = f"opr_date between date '{start}' and date '{end}'"
    for strategy in ("model_p50", "band_fade_k100"):
        days = build.query(
            "select distinct cast(opr_date as varchar) as d from marts.fct_pnl_daily"
            f" where strategy_id = '{strategy}' and forecast_source = 'live'"
            f" and settlement_status = 'settled' and {in_window} order by 1"
        )
        assert days["d"].tolist() == named, strategy
    scored = build.query(
        "select cast(opr_date as varchar) as d from marts.fct_forecast_error_daily"
        f" where forecast_source = 'live' and horizon_days = 1 and {in_window} order by 1"
    )
    assert scored["d"].tolist() == named


@BOTH_BUILDS
def test_pnl_headline_rows_exist_with_a_value_and_a_baseline_where_the_catalog_names_one(
    request, fixture
):
    build = request.getfixturevalue(fixture)
    seed = read_seed("headline_metrics")
    expected = sorted(m for m in seed["metric_id"] if m.split(".")[0] in PNL_SECTIONS)
    assert expected, "the headline seed names no storage or trading row"
    rows = _metrics(build, "is_headline and section in ('storage', 'trading')")
    assert rows["metric_id"].tolist() == expected
    assert rows["value"].notna().all()
    assert (rows["n_days_provisional"] == 0).all()
    assert rows[WINDOW_COLUMNS].notna().all().all()
    assert (rows["n_days"] >= 1).all()
    # A headline carries a baseline exactly when its catalog row names one: the capture and
    # selection rows are read against a peer, the decomposition rows stand alone.
    catalog = read_seed("metric_catalog")
    baselined = set(catalog.loc[catalog["baseline_kind"] != "none", "metric_key"])
    has_baseline = rows["metric_id"].map(lambda m: m.split(".")[-1] in baselined)
    assert (rows["baseline_value"].notna() == has_baseline).all()
    assert (rows["baseline_label"].notna() == has_baseline).all()
    assert has_baseline.any()
    # Both books in the block: the storage book of record against yesterday's prices and the
    # trading book of record's selection with its t-statistic, next to the flat premium and
    # the hour-shape term that make up its gross PnL with it.
    ids = set(rows["metric_id"])
    assert any(i.startswith("storage.") and i.endswith(".capture_vs_perfect") for i in ids)
    for key in ("premium_flat", "hour_shape", "selection", "t_stat_selection"):
        assert any(
            i.startswith("trading.band_fade_k100.") and i.endswith(f".{key}") for i in ids
        ), key


@BOTH_BUILDS
def test_a_baseline_strategy_is_not_read_against_itself(request, fixture):
    """The catalog's strategy baseline (`naive_recent` for the storage measures,
    `naive_band_fade` for selection) applies to every strategy's row of the measure except the
    baseline strategy's own, which carries neither label nor value; and the rows that are a
    strategy compared with itself or zero by construction are not published at all."""
    build = request.getfixturevalue(fixture)
    rows = _metrics(build, "section in ('storage', 'trading')")
    catalog = read_seed("metric_catalog")
    refs = set(catalog.loc[catalog["baseline_kind"] == "strategy", "baseline_ref"])
    assert refs
    strategies = set(read_seed("strategies")["strategy_id"])
    own = rows[rows["metric_id"].map(lambda m: _strategy_of(m, strategies) in refs)]
    assert len(own) > 0
    assert own["baseline_label"].isna().all() and own["baseline_value"].isna().all()
    ids = set(rows["metric_id"])
    assert not any(".naive_recent." in i and i.endswith(".value_vs_naive_recent") for i in ids)
    assert any(".model_p50." in i and i.endswith(".value_vs_naive_recent") for i in ids)
    # the perfect-foresight schedule captures all of itself on every window
    assert not any(".perfect_foresight." in i and i.endswith(".capture_vs_perfect") for i in ids)
    assert any(".model_p50." in i and i.endswith(".capture_vs_perfect") for i in ids)
    always_supply = {i for i in ids if i.startswith("trading.always_supply.")}
    assert always_supply
    assert not any(i.split(".")[-1] in ALWAYS_SUPPLY_UNPUBLISHED for i in always_supply)
    assert any(i.endswith(".mean_dart") for i in always_supply)
    assert any(i.endswith(".gross.gross") for i in always_supply)


@BOTH_BUILDS
def test_always_supply_history_rows_are_headlines_only_when_featured(request, fixture):
    """A `cy*` row of `always_supply` is a headline only when its settled days cover at least
    98% of the window and no day is provisional; otherwise it is published with its real span
    and stays off the README block. The headline half guards a future seed edit: the current
    seed features no `always_supply` row."""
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
    # carries that value as its metric, and no baseline of its own
    prefix = "storage.bess_sp15_100mw_4h."
    model = rows[rows["metric_id"] == prefix + "model_p50.oos_pristine.capture_vs_perfect"]
    peer = rows[rows["metric_id"] == prefix + "naive_recent.oos_pristine.capture_vs_perfect"]
    assert len(model) == 1 and len(peer) == 1
    assert model["baseline_value"].iloc[0] == pytest.approx(peer["value"].iloc[0], abs=1e-9)
    assert model["n_days"].iloc[0] == peer["n_days"].iloc[0]
    assert peer["baseline_value"].isna().all()


def test_the_published_metrics_model_stays_under_200_lines():
    assert len(MODEL_FILE.read_text().splitlines()) < 200
