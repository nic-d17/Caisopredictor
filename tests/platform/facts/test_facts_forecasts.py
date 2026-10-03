"""Landing of the forecast family: every row gets a UTC key by row position inside its Pacific
day, on 23-, 24- and 25-hour days alike, and the file quirks (legacy files without provenance,
re-issue file names, two tables of scored rows) land as flags, not as surprises."""

import dataclasses
from datetime import date, timedelta

import numpy as np
import pandas as pd
import pytest

from caiso_platform.facts import forecasts
from caiso_platform.io import read_parquet
from caiso_platform.timeutil import pt_day_hours_utc

NODE = "TH_SP15_GEN-APND"
MARKET_TZ = "America/Los_Angeles"
REPLAY_COLUMNS = "date he_pt p10 p50 p90 p50_before actual naive naive_weekly in_sample".split()


def write_issued_file(out_dir, target, *, legacy=False, reissue=None):
    """A forecast file as `_emit_forecast` writes it: index `interval_start_pt` (naive Pacific
    wall clock), he_pt = Pacific clock hour + 1, quantiles rounded to 2 dp, then the issue
    stamp and the generation tag repeated on every row. On the fall-back day the file holds
    two `01:00` rows and two `he_pt = 2`."""
    pt = pt_day_hours_utc(target).tz_convert(MARKET_TZ)
    base = np.linspace(20.0, 60.0, len(pt))
    table = pd.DataFrame(
        {
            "he_pt": np.asarray(pt.hour + 1),
            "p10": (base - 5).round(2),
            "p50": base.round(2),
            "p90": (base + 9).round(2),
        },
        index=pt.strftime("%Y-%m-%d %H:%M"),
    )
    table.index.name = "interval_start_pt"
    if not legacy:
        issued = pd.Timestamp(f"{target - timedelta(days=1)} 09:40", tz=MARKET_TZ)
        table["issued_at_utc"] = issued.tz_convert("UTC").isoformat()
        table["model_gen"] = "fcst@2026-07-06+wf"
    stem = f"dam_{NODE}_{target}"
    if reissue:
        stem += f".reissue-{reissue}Z"
    out_dir.mkdir(parents=True, exist_ok=True)
    table.to_csv(out_dir / f"{stem}.csv")
    return table


def scored_rows(target, model_gen, n):
    """The first n rows of a scored day in the eight-column scorecard layout."""
    he = pt_day_hours_utc(target).tz_convert(MARKET_TZ).hour + 1
    return pd.DataFrame(
        {
            "date": str(target),
            "node": NODE,
            "model_gen": model_gen,
            "he_pt": np.asarray(he[:n]),
            "p10": 10.0,
            "p50": 20.0,
            "p90": 30.0,
            "actual": np.arange(n, dtype=float),
        }
    )


@pytest.fixture
def ctx(tmp_ctx, tmp_path):
    return dataclasses.replace(tmp_ctx, forecasts_dir=tmp_path / "forecasts")


@pytest.mark.parametrize(
    ("target", "n_hours"),
    [(date(2026, 3, 8), 23), (date(2026, 7, 8), 24), (date(2026, 11, 1), 25)],
)
def test_issued_rows_are_stamped_by_position_on_every_day_length(ctx, target, n_hours):
    table = write_issued_file(ctx.forecasts_dir, target)
    assert len(table) == n_hours
    if n_hours == 25:
        assert list(table.index.str[-5:]).count("01:00") == 2
        assert (table["he_pt"] == 2).sum() == 2
    forecasts.land_issued(ctx)
    landed = read_parquet("issued_forecasts", ctx)
    assert len(landed) == n_hours
    assert list(landed["row_in_file"]) == list(range(1, n_hours + 1))
    assert list(landed["hour_seq"]) == list(range(1, n_hours + 1))
    assert landed["ts_utc"].nunique() == n_hours
    assert list(landed["ts_utc"]) == list(pt_day_hours_utc(target))
    assert (landed["expected_hours"] == n_hours).all()
    assert (landed["n_rows_in_file"] == n_hours).all()
    assert (landed["target_date"] == target).all() and (landed["node"] == NODE).all()
    assert not landed["is_reissue_file"].any()
    assert landed["issued_at_utc"].notna().all()
    assert (landed["model_gen"] == "fcst@2026-07-06+wf").all()
    assert landed["p10"].tolist() == table["p10"].tolist()


def test_legacy_file_lands_null_provenance_and_reissue_name_sets_the_flag(ctx):
    write_issued_file(ctx.forecasts_dir, date(2026, 7, 4), legacy=True)
    write_issued_file(ctx.forecasts_dir, date(2026, 7, 9))
    write_issued_file(ctx.forecasts_dir, date(2026, 7, 9), reissue="20260708T2252")
    forecasts.land_issued(ctx)
    landed = read_parquet("issued_forecasts", ctx)
    by_file = landed.groupby("file_name")
    legacy = by_file.get_group(f"dam_{NODE}_2026-07-04.csv")
    assert legacy["issued_at_utc"].isna().all() and legacy["model_gen"].isna().all()
    assert legacy["hour_seq"].tolist() == list(range(1, 25))
    reissue = by_file.get_group(f"dam_{NODE}_2026-07-09.reissue-20260708T2252Z.csv")
    assert reissue["is_reissue_file"].all()
    assert (reissue["target_date"] == date(2026, 7, 9)).all()
    morning = by_file.get_group(f"dam_{NODE}_2026-07-09.csv")
    assert not morning["is_reissue_file"].any()
    assert len(landed) == 72 and landed["issued_at_utc"].notna().sum() == 48


def test_png_and_other_files_in_the_forecast_directory_are_ignored(ctx):
    write_issued_file(ctx.forecasts_dir, date(2026, 7, 8))
    (ctx.forecasts_dir / f"dam_{NODE}_2026-07-08.png").write_bytes(b"not a csv")
    (ctx.forecasts_dir / "replay_k1_2026-03-01_2026-07-04.csv").write_text("date,he_pt\n")
    forecasts.land_issued(ctx)
    landed = read_parquet("issued_forecasts", ctx)
    assert landed["file_name"].unique().tolist() == [f"dam_{NODE}_2026-07-08.csv"]


def test_scorecard_with_a_25_hour_day_lands_25_distinct_hours(ctx):
    ctx.forecasts_dir.mkdir()
    long_day = date(2026, 11, 1)
    scorecard = pd.concat(
        [
            scored_rows(date(2026, 10, 31), "fcst@2026-07-06+wf", 24),
            scored_rows(long_day, "fcst@2026-07-06+wf", 25),
        ],
        ignore_index=True,
    )
    scorecard.to_csv(ctx.forecasts_dir / "scorecard.csv", index=False)
    reissues = pd.concat(
        [
            scored_rows(long_day, "fcst@2026-07-06", 25),
            scored_rows(long_day, "fcst@2026-07-07", 25),
        ],
        ignore_index=True,
    )
    reissues.to_csv(ctx.forecasts_dir / "reissues.csv", index=False)
    forecasts.land_scored(ctx)
    landed = read_parquet("scored_forecasts", ctx)
    assert len(landed) == 24 + 25 * 3
    scored = landed[(landed["score_table"] == "scorecard") & (landed["target_date"] == long_day)]
    assert len(scored) == 25 and scored["ts_utc"].nunique() == 25
    assert scored["hour_seq"].tolist() == list(range(1, 26))
    assert scored["he_pt"].tolist() == [1, 2, 2, *range(3, 25)]
    assert list(scored["ts_utc"]) == list(pt_day_hours_utc(long_day))
    # Each model generation of a re-issued day is its own block, stamped on its own.
    by_gen = landed[landed["score_table"] == "reissues"].groupby("model_gen")
    assert {g: rows["ts_utc"].nunique() for g, rows in by_gen} == {
        "fcst@2026-07-06": 25,
        "fcst@2026-07-07": 25,
    }
    last_row = landed.groupby(["score_table", "target_date", "model_gen"])["row_in_day"].max()
    assert last_row.tolist() == [25, 25, 24, 25]


def test_partial_day_maps_through_he_pt_and_a_partial_25_hour_day_is_unresolved(ctx):
    ctx.forecasts_dir.mkdir()
    scorecard = pd.concat(
        [
            scored_rows(date(2026, 3, 8), "fcst@2026-07-06+wf", 20),
            scored_rows(date(2026, 11, 1), "fcst@2026-07-06+wf", 20),
        ],
        ignore_index=True,
    )
    scorecard.to_csv(ctx.forecasts_dir / "scorecard.csv", index=False)
    forecasts.land_scored(ctx)
    landed = read_parquet("scored_forecasts", ctx)
    short = landed[landed["target_date"] == date(2026, 3, 8)]
    assert short["hour_seq"].tolist() == list(range(1, 21))
    assert short["ts_utc"].notna().all()
    unresolved = landed[landed["target_date"] == date(2026, 11, 1)]
    assert unresolved["hour_seq"].isna().all() and unresolved["ts_utc"].isna().all()


def test_replay_landing_flags_partial_days_and_renames_naive(ctx):
    folder = ctx.derived_dir / "replay"
    folder.mkdir(parents=True)
    rows = []
    for target, n in [(date(2026, 3, 8), 23), (date(2026, 3, 9), 24), (date(2026, 3, 11), 23)]:
        he = pt_day_hours_utc(target).tz_convert(MARKET_TZ).hour + 1
        in_sample = int(target < date(2026, 3, 10))
        rows += [
            [str(target), int(h), 1.0, 2.0, 3.0, 2.5, 4.0, 5.0, 6.0, in_sample] for h in he[:n]
        ]
    frame = pd.DataFrame(rows, columns=REPLAY_COLUMNS)
    frame.to_csv(folder / "replay_k3_2026-03-01_2026-08-28.csv", index=False)
    (folder / "replay_k3_TH_SP15_GEN-APND_2026-05-02.png").write_bytes(b"")
    forecasts.land_replay(ctx)
    landed = read_parquet("replay_forecasts", ctx)
    assert len(landed) == 70 and (landed["horizon_days"] == 3).all()
    assert (landed["node"] == NODE).all() and landed["ts_utc"].notna().all()
    by_day = landed.groupby("target_date")
    assert by_day["is_complete_day"].first().tolist() == [True, True, False]
    assert by_day["n_rows_in_day"].first().tolist() == [23, 24, 23]
    assert by_day["expected_hours"].first().tolist() == [23, 24, 24]
    assert "naive" not in landed.columns and (landed["naive_recent"] == 5.0).all()
    assert landed["in_sample"].dtype == bool and landed["in_sample"].sum() == 47
    first_day = landed.loc[landed["target_date"] == date(2026, 3, 8), "ts_utc"]
    assert first_day.tolist() == list(pt_day_hours_utc(date(2026, 3, 8)))


def test_nothing_to_land_writes_empty_typed_files(ctx):
    ctx.forecasts_dir.mkdir()
    for result in forecasts.build(ctx):
        assert result.rows == 0
    for table in forecasts.TABLES:
        assert read_parquet(table, ctx).empty
