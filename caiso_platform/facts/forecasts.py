"""Forecast-landing fact step: the forecast files get a UTC key.

The issued forecasts, the scorecard, the re-issue table and the replay output key their rows by
Pacific date and `he_pt`, and carry no UTC stamp. `he_pt` repeats on the 25-hour day, so a
file alone cannot say which of its two HE 2 rows is which: only row order can. Each landing
function therefore reads a file in order, splits it into Pacific-day blocks and stamps every
row with `(hour_seq, ts_utc)` through `timeutil.stamp_day_rows` (by position when the block is
complete, through `he_pt` when a non-25-hour day is partial, null otherwise). The Parquet files
written here are the only way these rows enter the warehouse.
"""

from __future__ import annotations

import re
from datetime import date
from pathlib import Path

import pandas as pd

from caiso_platform import schemas
from caiso_platform.io import FactResult, write_parquet
from caiso_platform.paths import BuildContext
from caiso_platform.timeutil import pt_day_hours_utc, stamp_day_rows

TABLES = (
    "issued_forecasts",
    "scored_forecasts",
    "replay_forecasts",
)

# dam_<node>_<target>.csv, or dam_<node>_<target>.reissue-<%Y%m%dT%H%M>Z.csv when a pre-deadline
# file already existed (the forecaster never overwrites its scorecard evidence). PNGs share the
# stem, hence the .csv anchor.
ISSUED_FILE = re.compile(
    r"^dam_(?P<node>.+)_(?P<target>\d{4}-\d{2}-\d{2})(?P<reissue>\.reissue-\d{8}T\d{4}Z)?\.csv$"
)
REPLAY_FILE = re.compile(r"^replay_k(?P<k>[1-7])_(\d{4}-\d{2}-\d{2})_(\d{4}-\d{2}-\d{2})\.csv$")


def _stamp_blocks(df: pd.DataFrame, block: pd.Series, target: pd.Series) -> pd.DataFrame:
    """Add `row_in_day`, `hour_seq` and `ts_utc` to a frame whose rows form blocks (one Pacific
    day each, `target`) in file order. `block` is the grouping key: the day itself, or the day
    and model generation where a day is scored more than once."""
    out = df.copy()
    out["row_in_day"] = pd.array(out.groupby(block, sort=False).cumcount() + 1, dtype="Int32")
    seq: dict[int, int | None] = {}
    ts: dict[int, pd.Timestamp | None] = {}
    for _, rows in out.groupby(block, sort=False):
        s, t = stamp_day_rows(target[rows.index[0]], list(rows["he_pt"]))
        seq.update(zip(rows.index, s, strict=True))
        ts.update(zip(rows.index, t, strict=True))
    out["hour_seq"] = pd.array([seq[i] for i in out.index], dtype="Int32")
    out["ts_utc"] = pd.to_datetime(
        pd.Series([ts[i] for i in out.index], index=out.index, dtype=object), utc=True
    )
    return out


def _land(table: str, frames: list[pd.DataFrame], ctx: BuildContext) -> FactResult:
    """Columns in registry order; nothing to land writes the empty typed file."""
    if not frames:
        return write_parquet(table, None, ctx)
    df = pd.concat(frames, ignore_index=True)
    return write_parquet(table, df[schemas.column_names(table)], ctx)


def issued_files(forecasts_dir: Path) -> list[tuple[Path, re.Match]]:
    return [(p, m) for p in sorted(forecasts_dir.iterdir()) if (m := ISSUED_FILE.match(p.name))]


def land_issued(ctx: BuildContext) -> FactResult:
    """One row per line of every issued forecast file. The two oldest files predate issue
    provenance and land null `issued_at_utc` and `model_gen`; the issue model decides what
    that means (`untagged`)."""
    frames = []
    for path, m in issued_files(ctx.forecasts_dir):
        target = date.fromisoformat(m["target"])
        raw = pd.read_csv(path, dtype={"interval_start_pt": str, "model_gen": str})
        raw["target_date"] = target
        stamped = _stamp_blocks(raw, raw["target_date"], raw["target_date"])
        issued_at = (
            pd.to_datetime(raw["issued_at_utc"], utc=True)
            if "issued_at_utc" in raw.columns
            else pd.Series(pd.NaT, index=raw.index).dt.tz_localize("UTC")
        )
        frames.append(
            pd.DataFrame(
                {
                    "file_name": path.name,
                    "node": m["node"],
                    "target_date": target,
                    "is_reissue_file": m["reissue"] is not None,
                    "row_in_file": stamped["row_in_day"],
                    "hour_seq": stamped["hour_seq"],
                    "ts_utc": stamped["ts_utc"],
                    "interval_start_pt": raw["interval_start_pt"],
                    "he_pt": raw["he_pt"].astype("Int32"),
                    "p10": raw["p10"].astype(float),
                    "p50": raw["p50"].astype(float),
                    "p90": raw["p90"].astype(float),
                    "issued_at_utc": issued_at,
                    "model_gen": raw["model_gen"] if "model_gen" in raw.columns else None,
                    "n_rows_in_file": pd.array([len(raw)] * len(raw), dtype="Int32"),
                    "expected_hours": pd.array(
                        [len(pt_day_hours_utc(target))] * len(raw), dtype="Int32"
                    ),
                }
            )
        )
    return _land("issued_forecasts", frames, ctx)


def land_scored(ctx: BuildContext) -> FactResult:
    """scorecard.csv (forecasts scored as live) and reissues.csv (post-deadline issues kept for
    comparison), stacked with `score_table` saying which. Blocks are `(date, node, model_gen)`
    in file order, which `evaluate` keeps chronological within a day."""
    frames = []
    for name in ("scorecard", "reissues"):
        path = ctx.forecasts_dir / f"{name}.csv"
        if not path.exists():
            continue
        raw = pd.read_csv(path, dtype={"date": str, "node": str, "model_gen": str})
        if raw.empty:
            continue
        raw["target_date"] = raw["date"].map(date.fromisoformat)
        block = raw["date"] + "|" + raw["node"] + "|" + raw["model_gen"]
        stamped = _stamp_blocks(raw, block, raw["target_date"])
        frames.append(
            stamped.assign(
                score_table=name,
                he_pt=stamped["he_pt"].astype("Int32"),
                p10=stamped["p10"].astype(float),
                p50=stamped["p50"].astype(float),
                p90=stamped["p90"].astype(float),
                actual=stamped["actual"].astype(float),
            )
        )
    return _land("scored_forecasts", frames, ctx)


def replay_files(derived_dir: Path) -> list[tuple[Path, int]]:
    folder = derived_dir / "replay"
    if not folder.exists():
        return []
    return [(p, int(m["k"])) for p in sorted(folder.iterdir()) if (m := REPLAY_FILE.match(p.name))]


def land_replay(ctx: BuildContext) -> FactResult:
    """Every replay CSV the replay step wrote, one horizon per file. The forecaster drops hours
    whose features are missing, so a day can be partial; it is landed as it is and flagged
    through `is_complete_day` (rows = hours of that Pacific day), which keeps partial days out
    of the skill figures."""
    frames = []
    for path, k in replay_files(ctx.derived_dir):
        raw = pd.read_csv(path, dtype={"date": str})
        if raw.empty:
            continue
        raw["target_date"] = raw["date"].map(date.fromisoformat)
        stamped = _stamp_blocks(raw, raw["date"], raw["target_date"])
        n_rows = stamped.groupby("date")["he_pt"].transform("size")
        expected = stamped["target_date"].map(lambda d: len(pt_day_hours_utc(d)))
        frames.append(
            stamped.assign(
                file_name=path.name,
                horizon_days=pd.array([k] * len(stamped), dtype="Int32"),
                node=ctx.node,
                he_pt=stamped["he_pt"].astype("Int32"),
                p10=stamped["p10"].astype(float),
                p50=stamped["p50"].astype(float),
                p90=stamped["p90"].astype(float),
                p50_before=stamped["p50_before"].astype(float),
                actual=stamped["actual"].astype(float),
                naive_recent=stamped["naive"].astype(float),
                naive_weekly=stamped["naive_weekly"].astype(float),
                in_sample=stamped["in_sample"].astype(int).astype(bool),
                n_rows_in_day=n_rows.astype("Int32"),
                expected_hours=expected.astype("Int32"),
                is_complete_day=(n_rows == expected),
            )
        )
    return _land("replay_forecasts", frames, ctx)


def build(ctx: BuildContext) -> list[FactResult]:
    return [land_issued(ctx), land_scored(ctx), land_replay(ctx)]
