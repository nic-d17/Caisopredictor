"""The virtual-bid rules on hand-made forecasts and prices: which hours get a bid, at what
limit, with which information stamp, and which forecast rows may never become a position (an
in-sample replay day, a late, untagged, horizon-2 or re-issue file). Nothing here reads a
real-time price."""

import dataclasses
from datetime import date, timedelta

import numpy as np
import pandas as pd
import pytest

from caiso_platform import schemas
from caiso_platform.facts import bids
from caiso_platform.io import read_parquet, write_parquet
from caiso_platform.timeutil import bid_deadline_utc, pt_day_hours_utc

NODE = "TH_SP15_GEN-APND"
MARKET_TZ = "America/Los_Angeles"


def forecast_frame(target, *, issued_pt=None, p10=20.0, p50=30.0, p90=45.0):
    """One forecast day as the landed files carry it: every UTC hour of the Pacific day with
    quantiles rising through the day, and the issue stamp when given."""
    ts = pt_day_hours_utc(target)
    ramp = np.arange(len(ts), dtype=float)
    frame = pd.DataFrame(
        {
            "node": NODE,
            "target_date": target,
            "ts_utc": ts,
            "p10": p10 + ramp,
            "p50": p50 + ramp,
            "p90": p90 + ramp,
        }
    )
    if issued_pt is not None:
        frame["issued_at_utc"] = pd.Timestamp(issued_pt, tz=MARKET_TZ).tz_convert("UTC")
    return frame


def hourly_prices(start_utc, end_utc, *, seed=0):
    """A day-ahead price series with a daily shape and noise, indexed by UTC hour."""
    idx = pd.date_range(start_utc, end_utc, freq="h", tz="UTC", inclusive="left")
    rng = np.random.default_rng(seed)
    clock = idx.tz_convert(MARKET_TZ).hour.to_numpy()
    values = 30 + 25 * np.sin((clock - 6) / 24 * 2 * np.pi) + rng.normal(0, 4, len(idx))
    return pd.Series(values, index=idx, name="lmp")


def test_band_fade_skips_hours_whose_quantiles_do_not_rise():
    fc = forecast_frame(date(2026, 7, 8))
    fc.loc[fc.index[3], "p10"] = fc.loc[fc.index[3], "p50"]  # p10 == p50
    fc.loc[fc.index[7], "p90"] = fc.loc[fc.index[7], "p50"] - 1  # p90 < p50
    out = bids.band_fade_bids(fc, k=1.0, strategy_id="band_fade_k100", forecast_source="replay")
    assert len(out) == 2 * 22
    skipped = {fc.loc[fc.index[3], "ts_utc"], fc.loc[fc.index[7], "ts_utc"]}
    assert skipped.isdisjoint(set(out["ts_utc"]))


def test_band_fade_places_exactly_one_bid_per_side_per_hour():
    fc = forecast_frame(date(2026, 7, 8))
    out = bids.band_fade_bids(fc, k=1.0, strategy_id="band_fade_k100", forecast_source="replay")
    counts = out.groupby(["ts_utc", "side"]).size()
    assert (counts == 1).all()
    assert set(out["side"]) == {"supply", "demand"}
    assert out.groupby("side")["ts_utc"].nunique().tolist() == [24, 24]
    assert (out["bid_mw"] == 1.0).all()
    assert list(out.columns) == schemas.column_names("virtual_bids")


@pytest.mark.parametrize(
    ("k", "supply", "demand"),
    [(1.0, 45.0, 20.0), (0.5, 37.5, 25.0), (0.0, 30.0, 30.0)],
)
def test_band_fade_limits_for_each_k(k, supply, demand):
    fc = forecast_frame(date(2026, 7, 8)).iloc[:1]
    out = bids.band_fade_bids(fc, k=k, strategy_id="x", forecast_source="replay")
    limits = out.set_index("side")["limit_price_usd_mwh"]
    assert limits["supply"] == pytest.approx(supply)
    assert limits["demand"] == pytest.approx(demand)


def test_band_fade_on_the_25_hour_day_yields_25_instants_per_side():
    fc = forecast_frame(date(2025, 11, 2))
    assert len(fc) == 25
    out = bids.band_fade_bids(fc, k=1.0, strategy_id="x", forecast_source="replay")
    per_side = out.groupby("side")["ts_utc"].nunique()
    assert per_side.tolist() == [25, 25]
    assert len(out) == 50


def test_band_fade_stamps_the_cutoff_and_the_issue_without_any_price_information():
    fc = forecast_frame(date(2026, 7, 8), issued_pt="2026-07-07 09:40")
    out = bids.band_fade_bids(fc, k=1.0, strategy_id="x", forecast_source="live")
    assert (out["info_cutoff_utc"] == pd.Timestamp("2026-07-07 17:00", tz="UTC")).all()
    assert (out["forecast_issued_at_utc"] == pd.Timestamp("2026-07-07 16:40", tz="UTC")).all()
    assert out["info_max_da_ts_utc"].isna().all()
    replay = bids.band_fade_bids(
        fc.drop(columns="issued_at_utc"), k=1.0, strategy_id="x", forecast_source="replay"
    )
    assert replay["forecast_issued_at_utc"].isna().all()


@pytest.mark.parametrize(
    ("target", "cutoff_utc"),
    [
        (date(2026, 3, 8), "2026-03-07 18:00"),  # deadline on a PST day
        (date(2026, 3, 9), "2026-03-08 17:00"),  # deadline on the spring-forward day: PDT
        (date(2025, 11, 2), "2025-11-01 17:00"),  # PDT
        (date(2025, 11, 3), "2025-11-02 18:00"),  # deadline on the fall-back day: PST
    ],
)
def test_info_cutoff_is_ten_pacific_on_the_day_before_across_dst(target, cutoff_utc):
    out = bids.always_supply_bids([target], node=NODE)
    assert (out["info_cutoff_utc"] == pd.Timestamp(cutoff_utc, tz="UTC")).all()
    assert bid_deadline_utc(target) == pd.Timestamp(cutoff_utc, tz="UTC")


def test_always_supply_is_one_price_taking_supply_bid_per_hour():
    out = bids.always_supply_bids([date(2026, 3, 8), date(2026, 7, 8)], node=NODE)
    assert len(out) == 23 + 24
    assert (out["side"] == "supply").all()
    assert out["limit_price_usd_mwh"].isna().all()
    assert out["ts_utc"].is_unique
    assert (out["strategy_id"] == "always_supply").all()
    assert (out["forecast_source"] == "none").all()


def test_naive_band_uses_only_days_before_delivery():
    prices = hourly_prices("2026-05-01", "2026-07-01")
    day = date(2026, 6, 15)
    full = bids.naive_band_bids(prices, [day], node=NODE)
    cut = prices[prices.index < pt_day_hours_utc(day)[0]]
    truncated = bids.naive_band_bids(cut, [day], node=NODE)
    pd.testing.assert_frame_equal(full, truncated)
    assert len(full) == 48
    assert (full["info_max_da_ts_utc"] < pt_day_hours_utc(day)[0]).all()
    assert (full["info_max_da_ts_utc"] >= pt_day_hours_utc(day - timedelta(days=1))[0]).all()
    # The band is the empirical 10th/90th percentile of the same clock hour over D-28..D-1.
    local = cut.index.tz_convert(MARKET_TZ)
    window = cut[(local.date >= day - timedelta(days=28)) & (local.date < day)]
    first_hour = window[window.index.tz_convert(MARKET_TZ).hour == 0]
    lo, hi = np.quantile(first_hour.to_numpy(), [0.1, 0.9])
    bid = full[full["ts_utc"] == pt_day_hours_utc(day)[0]].set_index("side")
    assert bid.loc["supply", "limit_price_usd_mwh"] == pytest.approx(hi)
    assert bid.loc["demand", "limit_price_usd_mwh"] == pytest.approx(lo)


def test_naive_band_skips_hours_with_fewer_than_21_observations():
    # 00:00 Pacific on 2026-05-26: exactly 20 complete Pacific days before June 15.
    prices = hourly_prices("2026-05-26 07:00", "2026-07-01")
    day = date(2026, 6, 15)
    assert bids.naive_band_bids(prices, [day], node=NODE).empty
    assert len(bids.naive_band_bids(prices, [date(2026, 6, 16)], node=NODE)) == 48
    flat = pd.Series(10.0, index=prices.index, name="lmp")  # degenerate band: p10 == p90
    assert bids.naive_band_bids(flat, [date(2026, 6, 20)], node=NODE).empty


def test_naive_band_on_dst_days_bids_every_instant():
    prices = hourly_prices("2025-09-20", "2025-11-10")
    fall_back = bids.naive_band_bids(prices, [date(2025, 11, 2)], node=NODE)
    assert fall_back.groupby("side")["ts_utc"].nunique().tolist() == [25, 25]
    prices = hourly_prices("2026-02-01", "2026-03-20")
    spring = bids.naive_band_bids(prices, [date(2026, 3, 8)], node=NODE)
    assert spring.groupby("side")["ts_utc"].nunique().tolist() == [23, 23]


def write_fmm_stamps(lake_raw_dir, start_utc, end_utc, *, drop_hour=None):
    """A year file of the FMM dataset with the stamp column only mattering: 15-minute rows."""
    directory = lake_raw_dir / "fmm_lmp" / NODE
    directory.mkdir(parents=True)
    stamps = pd.date_range(start_utc, end_utc, freq="15min", tz="UTC", inclusive="left")
    if drop_hour is not None:
        stamps = stamps[stamps.floor("h") != pd.Timestamp(drop_hour, tz="UTC")]
    frame = pd.DataFrame({"ts_utc": stamps.strftime("%Y-%m-%d %H:%M:%S+00:00")})
    for column in ("lmp", "mce", "mcc", "mcl", "mghg"):
        frame[column] = 0.0
    frame["fetched_at_utc"] = "2026-10-03 00:00:00+00:00"
    frame.to_csv(directory / f"{stamps[0].year}.csv", index=False)


def test_first_fmm_day_is_the_first_fully_covered_pacific_day(tmp_lake_ctx):
    assert bids.first_fmm_day(tmp_lake_ctx) is None
    # Files start 2026-06-10 00:00 UTC = 17:00 Pacific on 06-09, so 06-09 is partial; the hour
    # 2026-06-11 15:00 UTC is missing, so 06-11 is not covered either.
    write_fmm_stamps(
        tmp_lake_ctx.lake_raw_dir, "2026-06-10", "2026-06-20", drop_hour="2026-06-11 15:00"
    )
    assert bids.first_fmm_day(tmp_lake_ctx) == date(2026, 6, 10)


def test_baseline_days_start_on_the_first_fmm_day(tmp_lake_ctx):
    write_fmm_stamps(tmp_lake_ctx.lake_raw_dir, "2026-06-10", "2026-06-20")
    prices = hourly_prices("2026-05-01", "2026-07-01")
    lmp = prices.to_frame()
    days = bids.baseline_days(tmp_lake_ctx, lmp)
    assert days[0] == date(2026, 6, 10)
    assert days[-1] == date(2026, 6, 29)  # the series ends at 00:00 UTC = 17:00 PDT on 06-30
    assert bids.baseline_days(tmp_lake_ctx, None) == []


def issued_rows(target, *, issued_pt, file_name=None, reissue=False, n_rows=None):
    """Rows of one landed forecast file in the issued_forecasts layout."""
    ts = pt_day_hours_utc(target)
    n = len(ts) if n_rows is None else n_rows
    issued = pd.Series(
        [pd.NaT if issued_pt is None else pd.Timestamp(issued_pt, tz=MARKET_TZ)] * n,
        dtype="datetime64[ns, UTC]",
    )
    ramp = np.arange(n, dtype=float)
    return pd.DataFrame(
        {
            "file_name": file_name or f"dam_{NODE}_{target}{'.reissue-x' if reissue else ''}.csv",
            "node": NODE,
            "target_date": target,
            "is_reissue_file": reissue,
            "row_in_file": pd.array(np.arange(1, n + 1), dtype="Int32"),
            "hour_seq": pd.array(np.arange(1, n + 1), dtype="Int32"),
            "ts_utc": ts[:n],
            "interval_start_pt": ts[:n].tz_convert(MARKET_TZ).strftime("%Y-%m-%d %H:%M"),
            "he_pt": pd.array(np.asarray(ts[:n].tz_convert(MARKET_TZ).hour) + 1, dtype="Int32"),
            "p10": 20.0 + ramp,
            "p50": 30.0 + ramp,
            "p90": 45.0 + ramp,
            "issued_at_utc": issued,
            "model_gen": "fcst@2026-07-06+wf" if issued_pt else None,
            "n_rows_in_file": pd.array([n] * n, dtype="Int32"),
            "expected_hours": pd.array([len(ts)] * n, dtype="Int32"),
        }
    )


def replay_rows(target, *, horizon=1, in_sample=False, n_rows=None):
    ts = pt_day_hours_utc(target)
    n = len(ts) if n_rows is None else n_rows
    ramp = np.arange(n, dtype=float)
    return pd.DataFrame(
        {
            "file_name": f"replay_k{horizon}_2026-03-01_2026-08-28.csv",
            "horizon_days": pd.array([horizon] * n, dtype="Int32"),
            "node": NODE,
            "target_date": target,
            "row_in_day": pd.array(np.arange(1, n + 1), dtype="Int32"),
            "hour_seq": pd.array(np.arange(1, n + 1), dtype="Int32"),
            "ts_utc": ts[:n],
            "he_pt": pd.array(np.asarray(ts[:n].tz_convert(MARKET_TZ).hour) + 1, dtype="Int32"),
            "p10": 20.0 + ramp,
            "p50": 30.0 + ramp,
            "p90": 45.0 + ramp,
            "p50_before": 30.0 + ramp,
            "actual": 31.0 + ramp,
            "naive_recent": 29.0 + ramp,
            "naive_weekly": 28.0 + ramp,
            "in_sample": in_sample,
            "n_rows_in_day": pd.array([n] * n, dtype="Int32"),
            "expected_hours": pd.array([len(ts)] * n, dtype="Int32"),
            "is_complete_day": n == len(ts),
        }
    )


@pytest.fixture
def crafted_ctx(tmp_lake_ctx, tmp_path):
    """Inputs under tmp_path: a small day-ahead cache, FMM stamps from 2026-06-10, five issued
    files of which one is position-eligible, and four replay days of which one may be used."""
    data = tmp_path / "data"
    data.mkdir()
    prices = hourly_prices("2026-05-01", "2026-07-15")
    cache = prices.to_frame()
    cache["mcc"] = 0.0
    cache.to_csv(data / f"lmp_{NODE}.csv", index_label="ts_utc")
    write_fmm_stamps(tmp_lake_ctx.lake_raw_dir, "2026-06-10", "2026-07-15")
    ctx = dataclasses.replace(tmp_lake_ctx, data_dir=data)
    issued = pd.concat(
        [
            issued_rows(date(2026, 7, 8), issued_pt="2026-07-07 09:40"),  # live, eligible
            issued_rows(date(2026, 7, 8), issued_pt="2026-07-07 19:00", reissue=True),
            issued_rows(date(2026, 7, 9), issued_pt="2026-07-08 13:00"),  # late
            issued_rows(date(2026, 7, 10), issued_pt=None),  # untagged
            issued_rows(date(2026, 7, 11), issued_pt="2026-07-09 09:40"),  # horizon 2
            issued_rows(date(2026, 7, 12), issued_pt="2026-07-11 09:40", n_rows=23),  # short
        ],
        ignore_index=True,
    )
    write_parquet("issued_forecasts", issued[schemas.column_names("issued_forecasts")], ctx)
    replay = pd.concat(
        [
            replay_rows(date(2026, 6, 20)),  # out of sample, complete: used
            replay_rows(date(2026, 6, 21), in_sample=True),
            replay_rows(date(2026, 6, 22), horizon=2),
            replay_rows(date(2026, 6, 23), n_rows=20),  # partial day
        ],
        ignore_index=True,
    )
    write_parquet("replay_forecasts", replay[schemas.column_names("replay_forecasts")], ctx)
    return ctx


def test_build_takes_positions_only_from_eligible_forecast_rows(crafted_ctx):
    results = bids.build(crafted_ctx)
    assert [r.table for r in results] == ["virtual_bids"]
    out = read_parquet("virtual_bids", crafted_ctx)
    assert list(out.columns) == schemas.column_names("virtual_bids")
    forecast_driven = out[out["forecast_source"] != "none"]
    days = forecast_driven.groupby(["strategy_id", "forecast_source"])["target_date"].unique()
    for strategy in ("band_fade_k100", "band_fade_k050", "band_fade_k000"):
        assert list(days[(strategy, "live")]) == [date(2026, 7, 8)]
        assert list(days[(strategy, "replay")]) == [date(2026, 6, 20)]
    assert set(forecast_driven["strategy_id"]) == {
        "band_fade_k100",
        "band_fade_k050",
        "band_fade_k000",
    }
    live = forecast_driven[forecast_driven["forecast_source"] == "live"]
    assert (live["forecast_issued_at_utc"] == pd.Timestamp("2026-07-07 16:40", tz="UTC")).all()
    assert (
        forecast_driven[forecast_driven["forecast_source"] == "replay"]["forecast_issued_at_utc"]
        .isna()
        .all()
    )
    # The three k values come from the seed: k = 1 and k = 0 differ, k = 0 bids at P50.
    hour = forecast_driven[forecast_driven["ts_utc"] == pt_day_hours_utc(date(2026, 7, 8))[0]]
    limits = hour.set_index(["strategy_id", "side"])["limit_price_usd_mwh"]
    assert limits[("band_fade_k100", "supply")] == pytest.approx(45.0)
    assert limits[("band_fade_k000", "supply")] == pytest.approx(30.0)
    assert limits[("band_fade_k000", "demand")] == pytest.approx(30.0)


def test_build_starts_the_baselines_on_the_first_fmm_day(crafted_ctx):
    bids.build(crafted_ctx)
    out = read_parquet("virtual_bids", crafted_ctx)
    baselines = out[out["forecast_source"] == "none"]
    assert set(baselines["strategy_id"]) == {"naive_band_fade", "always_supply"}
    first = baselines.groupby("strategy_id")["target_date"].min()
    assert first.tolist() == [date(2026, 6, 10), date(2026, 6, 10)]
    assert (baselines["info_cutoff_utc"] < baselines["ts_utc"]).all()
    naive = baselines[baselines["strategy_id"] == "naive_band_fade"]
    assert naive["info_max_da_ts_utc"].notna().all()
    assert baselines[baselines["strategy_id"] == "always_supply"]["info_max_da_ts_utc"].isna().all()
    assert (naive["info_max_da_ts_utc"] < naive["ts_utc"]).all()


def test_build_writes_an_empty_typed_file_without_inputs(tmp_lake_ctx, tmp_path):
    data = tmp_path / "data"
    data.mkdir()
    ctx = dataclasses.replace(tmp_lake_ctx, data_dir=data)
    write_parquet("issued_forecasts", None, ctx)
    write_parquet("replay_forecasts", None, ctx)
    assert bids.build(ctx)[0].rows == 0
    assert read_parquet("virtual_bids", ctx).empty
