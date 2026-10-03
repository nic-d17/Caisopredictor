"""The forecast marts against independent computations: the replay skill row against pandas
over the replay CSV, the live day count against the build's own issue table and price mart,
and the newest issue day pending until its prices are in, on whichever data state each build
saw. Every assertion is a property of one build and reads its expectation from that build."""

import pandas as pd
import pytest
from core_steady import newest_issue_day

from caiso_platform.facts import forecasts
from caiso_platform.seeds import read_seed
from caiso_platform.timeutil import pt_day_hours_utc

pytestmark = pytest.mark.warehouse

BOTH_BUILDS = pytest.mark.parametrize("fixture", ["warehouse", "warehouse_steady"])


def _window(window_id):
    rows = read_seed("evaluation_windows").set_index("window_id")
    start = pd.Timestamp(rows.loc[window_id, "start_date"]).date()
    end = pd.Timestamp(rows.loc[window_id, "end_date"]).date()
    return start, end


def _skill_row(wh, forecast_source, horizon_days, window_id):
    rows = wh.query(
        f"select * from marts.rpt_forecast_skill where forecast_source = '{forecast_source}' "
        f"and horizon_days = {horizon_days} and window_id = '{window_id}'"
    )
    assert len(rows) == 1, (forecast_source, horizon_days, window_id)
    return rows.iloc[0]


@BOTH_BUILDS
def test_replay_k1_skill_over_oos_all_matches_pandas_on_the_replay_csv(request, fixture):
    wh = request.getfixturevalue(fixture)
    [(path, _)] = [(p, k) for p, k in forecasts.replay_files(wh.ctx.derived_dir) if k == 1]
    csv = pd.read_csv(path, dtype={"date": str})
    csv["day"] = csv["date"].map(pd.Timestamp.fromisoformat).dt.date
    start, end = _window("oos_all")
    hours = csv.groupby("day")["he_pt"].transform("size")
    expected = csv["day"].map(lambda d: len(pt_day_hours_utc(d)))
    in_window = (csv["day"] >= start) & (csv["day"] <= end)
    rows = csv[(csv["in_sample"] == 0) & (hours == expected) & in_window]
    row = _skill_row(wh, "replay", 1, "oos_all")
    assert row["n_days"] == rows["day"].nunique()
    assert row["n_hours"] == len(rows)
    error = rows["p50"] - rows["actual"]
    assert row["mae_usd_mwh"] == pytest.approx(error.abs().mean(), abs=1e-9)
    assert row["bias_usd_mwh"] == pytest.approx(error.mean(), abs=1e-9)
    in_band = (rows["actual"] >= rows["p10"]) & (rows["actual"] <= rows["p90"])
    assert row["coverage_p10_p90"] == pytest.approx(in_band.mean(), abs=1e-9)
    # The CSV rounds its baselines to 2 dp; the mart uses the exact prices: half a cent.
    naive = (rows["naive"] - rows["actual"]).abs().mean()
    assert row["mae_naive_recent_usd_mwh"] == pytest.approx(naive, abs=0.005)
    weekly = (rows["naive_weekly"] - rows["actual"]).abs().mean()
    assert row["mae_naive_weekly_usd_mwh"] == pytest.approx(weekly, abs=0.005)
    assert row["mae_usd_mwh"] < row["mae_naive_recent_usd_mwh"] < row["mae_naive_weekly_usd_mwh"]


@BOTH_BUILDS
def test_live_skill_days_are_the_eligible_issues_priced_inside_the_window(request, fixture):
    """n_days of the live row equals, in the same build, the number of position-eligible
    issues whose target date lies in the window and whose every hour has a day-ahead price."""
    wh = request.getfixturevalue(fixture)
    start, end = _window("live_2026q3")
    counted = wh.query(
        f"""
        with priced as (
            select p.opr_date, count(*) = any_value(d.hours_in_day) as fully_priced
            from marts.fct_dam_prices_hourly p
            join marts.dim_date d using (opr_date)
            group by p.opr_date
        )
        select count(*) as n
        from intermediate.int_forecasts__issues i
        join priced on priced.opr_date = i.target_date
        where i.is_position_eligible and priced.fully_priced
          and i.target_date between date '{start}' and date '{end}'
        """
    )["n"].iloc[0]
    row = _skill_row(wh, "live", 1, "live_2026q3")
    assert row["n_days"] == counted
    assert start <= pd.Timestamp(row["first_date"]).date()
    assert pd.Timestamp(row["last_date"]).date() <= end
    assert row["n_days"] <= row["n_days_in_window"]
    # Live quantiles equal the scorecard's snapshot on scored days, so the window MAE equals
    # pandas over the scorecard rows of the days the mart counted.
    scorecard = pd.read_csv(wh.ctx.forecasts_dir / "scorecard.csv", dtype={"date": str})
    days = wh.query(
        "select opr_date from marts.fct_forecast_error_daily where forecast_source = 'live' "
        f"and opr_date between date '{start}' and date '{end}'"
    )["opr_date"].map(lambda d: pd.Timestamp(d).strftime("%Y-%m-%d"))
    scored = scorecard[scorecard["date"].isin(set(days))]
    assert scored["date"].nunique() == counted
    mae = (scored["p50"] - scored["actual"]).abs().mean()
    assert row["mae_usd_mwh"] == pytest.approx(mae, abs=1e-9)


def test_live_rows_exclude_untagged_late_and_reissue_files(warehouse):
    statuses = warehouse.query(
        "select distinct i.issue_status from marts.fct_forecast_hourly f "
        "join intermediate.int_forecasts__issues i "
        "  on i.target_date = f.opr_date and i.node = f.node and not i.is_reissue_file "
        "where f.forecast_source = 'live'"
    )
    assert statuses["issue_status"].tolist() == ["live"]
    ineligible = warehouse.query(
        "select target_date from intermediate.int_forecasts__issues where not is_position_eligible"
    )["target_date"]
    present = warehouse.query(
        "select distinct opr_date from marts.fct_forecast_hourly where forecast_source = 'live'"
    )["opr_date"]
    assert len(ineligible) > 0 and not set(ineligible) & set(present)


@BOTH_BUILDS
def test_newest_issue_day_is_pending_until_priced_and_scored_once_priced(request, fixture):
    """The newest issued forecast's day, on whichever data state the build saw. An issue that
    is not position-eligible (late, untagged, k=2) has no live rows. An eligible issue has a
    live error row for every hour of its day, an actual only where that hour has a day-ahead
    price, and a daily row only once every hour has one: pending after a morning issue (the
    morning state, and the committed files on every ordinary day), scored after a late
    scoring-only run. Eligibility and the priced hours are read from the build's own issue
    table and price mart, never from the other build."""
    wh = request.getfixturevalue(fixture)
    node = wh.ctx.node
    d = newest_issue_day(wh.ctx.forecasts_dir, node)
    hours = len(pt_day_hours_utc(d))
    issue = wh.query(
        "select is_position_eligible from intermediate.int_forecasts__issues "
        f"where node = '{node}' and target_date = date '{d}' and not is_reissue_file"
    )
    assert len(issue) == 1
    eligible = bool(issue["is_position_eligible"].iloc[0])
    priced = wh.query(
        "select count(*) as n from marts.fct_dam_prices_hourly "
        f"where node = '{node}' and opr_date = date '{d}'"
    )["n"].iloc[0]
    hourly = wh.query(
        "select count(*) as n, count(actual_usd_mwh) as priced, "
        "count(*) filter (where is_skill_eligible) as skill_eligible "
        "from marts.fct_forecast_error_hourly "
        f"where forecast_source = 'live' and node = '{node}' and opr_date = date '{d}'"
    ).iloc[0]
    daily = wh.query(
        "select count(*) as n from marts.fct_forecast_error_daily "
        f"where forecast_source = 'live' and node = '{node}' and opr_date = date '{d}'"
    )["n"].iloc[0]
    if fixture == "warehouse_steady":
        # The morning state cuts the price cache at 00:00 Pacific of d: pending by construction.
        assert priced == 0
    if not eligible:
        assert hourly["n"] == 0 and daily == 0
    elif priced < hours:  # pending: the morning state, and every morning snapshot
        assert hourly["n"] == hours and hourly["priced"] == priced == hourly["skill_eligible"]
        assert daily == 0
    else:  # scored: the late scoring-only state
        assert hourly["n"] == hours and hourly["priced"] == hours == hourly["skill_eligible"]
        assert daily == 1
    # The day is outside every window, so no skill row depends on which branch applied.
    windows = read_seed("evaluation_windows")
    assert (pd.to_datetime(windows["end_date"]).dt.date < d).all()


@BOTH_BUILDS
def test_hourly_error_sign_and_band_follow_the_forecaster(request, fixture):
    wh = request.getfixturevalue(fixture)
    bad = wh.query(
        "select count(*) as n from marts.fct_forecast_error_hourly "
        "where actual_usd_mwh is not null and ("
        "  abs(error_usd_mwh - (p50 - actual_usd_mwh)) > 1e-9"
        "  or in_band <> (actual_usd_mwh between p10 and p90)"
        "  or abs(abs_error_usd_mwh - abs(error_usd_mwh)) > 1e-9)"
    )["n"].iloc[0]
    assert bad == 0
