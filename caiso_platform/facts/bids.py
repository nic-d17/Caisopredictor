"""Virtual-bid fact step: the paper positions of the trading book.

Python decides what a 1 MW convergence bidder at the SP15 hub would have submitted before the
10:00 Pacific deadline on the day before delivery; nothing here reads the day-ahead price of the
delivery day or any real-time price. dbt clears the bids against the published day-ahead price,
liquidates the awards at the fifteen-minute market and attributes the result.

Three rules, fixed before any real-time price was joined to a forecast (the `strategies` seed is
the record):

- band fade (`band_fade_k100`, `_k050`, `_k000`): per hour with `p10 < p50 < p90`, virtual supply
  offered at `p50 + k (p90 - p50)` and virtual demand bid at `p50 - k (p50 - p10)`; k = 1 is the
  book of record, the other two are sensitivities reported next to it;
- naive band fade (`naive_band_fade`): the same rule with k = 1 and the band taken from the
  empirical 10th and 90th percentile of the day-ahead price at the same Pacific clock hour over
  the 28 delivery days before the delivery day;
- always supply (`always_supply`): 1 MW of price-taking virtual supply every hour (a null limit),
  which measures the unconditional day-ahead/real-time premium the book inherits.

Forecast-driven bids come from the landed forecast files: `live` from issues that were complete
and stamped at or before the deadline at horizon 1 (the Python twin of
`int_forecasts__issues.is_position_eligible`), `replay` from complete out-of-sample k=1 replay
days. Baselines carry `forecast_source = none` and start on the first Pacific day the committed
fifteen-minute price files cover completely, so no baseline day is pending for lack of a
real-time price; `first_fmm_day` reads those files' stamps and never a price.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import date

import numpy as np
import pandas as pd

from caiso_platform import estimator_api as est
from caiso_platform import schemas
from caiso_platform.io import FactResult, read_parquet, write_parquet
from caiso_platform.paths import BuildContext
from caiso_platform.seeds import read_seed
from caiso_platform.timeutil import MARKET_TZ, bid_deadline_utc, complete_pt_days, pt_day_hours_utc

TABLES = ("virtual_bids",)
ASSET_ID = "virtual_sp15_1mw"
BAND_FADE_STRATEGIES = ("band_fade_k100", "band_fade_k050", "band_fade_k000")
NAIVE_BAND_STRATEGY = "naive_band_fade"
ALWAYS_SUPPLY_STRATEGY = "always_supply"

COLUMNS = schemas.column_names("virtual_bids")


def first_fmm_day(ctx: BuildContext) -> date | None:
    """First Pacific day every hour of which has a stamp in the committed FMM files. Reads the
    `ts_utc` column only. The stamps are fifteen-minute, so they are bucketed to the hour before
    `complete_pt_days` compares row counts with the hours of each day."""
    directory = schemas.raw_path("fmm_lmp", ctx.lake_raw_dir, ctx.node)
    files = sorted(directory.glob("[0-9][0-9][0-9][0-9].csv")) if directory.is_dir() else []
    stamps = [pd.read_csv(path, usecols=["ts_utc"])["ts_utc"] for path in files]
    stamps = [s for s in stamps if len(s)]
    if not stamps:
        return None
    hours = pd.DatetimeIndex(pd.to_datetime(pd.concat(stamps), utc=True)).floor("h").unique()
    days = complete_pt_days(hours)
    return min(days) if days else None


def _empty_bids() -> pd.DataFrame:
    frame = pd.DataFrame({name: pd.Series(dtype=object) for name in COLUMNS})
    return _typed(frame)


def _typed(frame: pd.DataFrame) -> pd.DataFrame:
    """Column order and dtypes of the `virtual_bids` registry entry."""
    out = pd.DataFrame(index=frame.index)
    for name in ("strategy_id", "forecast_source", "node", "side"):
        out[name] = frame[name].astype(object)
    out["target_date"] = frame["target_date"].astype(object)
    for name in ("ts_utc", "info_cutoff_utc", "forecast_issued_at_utc", "info_max_da_ts_utc"):
        out[name] = pd.to_datetime(frame[name], utc=True)
    out["bid_mw"] = frame["bid_mw"].astype(float)
    out["limit_price_usd_mwh"] = frame["limit_price_usd_mwh"].astype(float)
    return out[COLUMNS].reset_index(drop=True)


def _two_sided(
    hours: pd.DataFrame,
    *,
    supply_limit: np.ndarray,
    demand_limit: np.ndarray,
    strategy_id: str,
    forecast_source: str,
    bid_mw: float,
) -> pd.DataFrame:
    """One supply and one demand bid per row of `hours` (columns node, target_date, ts_utc,
    forecast_issued_at_utc, info_max_da_ts_utc) at the given limits."""
    parts = []
    for side, limit in (("supply", supply_limit), ("demand", demand_limit)):
        parts.append(
            pd.DataFrame(
                {
                    "strategy_id": strategy_id,
                    "forecast_source": forecast_source,
                    "node": hours["node"].to_numpy(),
                    "target_date": hours["target_date"].to_numpy(),
                    "ts_utc": hours["ts_utc"].to_numpy(),
                    "side": side,
                    "bid_mw": float(bid_mw),
                    "limit_price_usd_mwh": np.asarray(limit, dtype=float),
                    "info_cutoff_utc": hours["info_cutoff_utc"].to_numpy(),
                    "forecast_issued_at_utc": hours["forecast_issued_at_utc"].to_numpy(),
                    "info_max_da_ts_utc": hours["info_max_da_ts_utc"].to_numpy(),
                }
            )
        )
    return _typed(pd.concat(parts, ignore_index=True))


def _cutoffs(target_dates: pd.Series) -> pd.Series:
    """`info_cutoff_utc` per row: the bid deadline of the delivery date."""
    deadlines = {d: bid_deadline_utc(d) for d in pd.unique(target_dates)}
    return pd.to_datetime(target_dates.map(deadlines), utc=True)


def band_fade_bids(
    fc: pd.DataFrame,
    *,
    k: float,
    strategy_id: str,
    forecast_source: str,
    bid_mw: float = 1.0,
) -> pd.DataFrame:
    """Band-fade bids from forecast rows (`node, target_date, ts_utc, p10, p50, p90`, and
    `issued_at_utc` for live issues). Hours whose quantiles are not strictly increasing are
    skipped. `forecast_issued_at_utc` is the issue stamp when the frame carries one, else null;
    `info_max_da_ts_utc` is null: the bid depends on no day-ahead price."""
    if fc.empty:
        return _empty_bids()
    fc = fc.loc[(fc["p10"] < fc["p50"]) & (fc["p50"] < fc["p90"])].copy()
    if fc.empty:
        return _empty_bids()
    hours = pd.DataFrame(
        {
            "node": fc["node"].to_numpy(),
            "target_date": fc["target_date"].to_numpy(),
            "ts_utc": pd.to_datetime(fc["ts_utc"], utc=True).to_numpy(),
            "info_cutoff_utc": _cutoffs(fc["target_date"]).to_numpy(),
            "forecast_issued_at_utc": (
                pd.to_datetime(fc["issued_at_utc"], utc=True).to_numpy()
                if "issued_at_utc" in fc.columns
                else pd.Series(pd.NaT, index=fc.index, dtype="datetime64[ns, UTC]").to_numpy()
            ),
            "info_max_da_ts_utc": pd.Series(
                pd.NaT, index=fc.index, dtype="datetime64[ns, UTC]"
            ).to_numpy(),
        }
    )
    p10, p50, p90 = (fc[c].to_numpy(dtype=float) for c in ("p10", "p50", "p90"))
    return _two_sided(
        hours,
        supply_limit=p50 + k * (p90 - p50),
        demand_limit=p50 - k * (p50 - p10),
        strategy_id=strategy_id,
        forecast_source=forecast_source,
        bid_mw=bid_mw,
    )


def _day_hours(days: Sequence[date], node: str) -> pd.DataFrame:
    """Every UTC hour of the given Pacific days with its Pacific clock hour label."""
    frames = []
    for day in days:
        ts = pt_day_hours_utc(day)
        frames.append(
            pd.DataFrame(
                {
                    "node": node,
                    "target_date": day,
                    "ts_utc": ts,
                    "he_pt": np.asarray(ts.tz_convert(MARKET_TZ).hour) + 1,
                }
            )
        )
    if not frames:
        return pd.DataFrame(columns=["node", "target_date", "ts_utc", "he_pt"])
    return pd.concat(frames, ignore_index=True)


def naive_band_bids(
    lmp: pd.Series,
    days: Sequence[date],
    *,
    node: str,
    lookback_days: int = 28,
    min_obs: int = 21,
    bid_mw: float = 1.0,
) -> pd.DataFrame:
    """Band-fade bids (k = 1) whose band is the empirical 10th and 90th percentile of the
    day-ahead price at the same Pacific clock hour over delivery days D-28 .. D-1 (linear
    interpolation, as `numpy.quantile`). An hour with fewer than `min_obs` observations or a
    band that is not strictly increasing is skipped. `lmp` is the day-ahead price indexed by UTC
    hour; only hours before 00:00 Pacific of the delivery day are read, and the latest one read
    is stamped as `info_max_da_ts_utc`."""
    s = lmp.dropna().sort_index()
    local = s.index.tz_convert(MARKET_TZ)
    history = pd.DataFrame(
        {
            "pt_ordinal": np.asarray([d.toordinal() for d in local.date], dtype=np.int64),
            "he_pt": np.asarray(local.hour) + 1,
            "ts_utc": s.index,
            "lmp": s.to_numpy(dtype=float),
        }
    )
    rows = []
    for day in sorted(set(days)):
        ordinal = day.toordinal()
        window = history[
            (history["pt_ordinal"] >= ordinal - lookback_days) & (history["pt_ordinal"] < ordinal)
        ]
        bands = {}
        for he, group in window.groupby("he_pt"):
            if len(group) < min_obs:
                continue
            lo, hi = np.quantile(group["lmp"].to_numpy(), [0.1, 0.9])
            if lo < hi:
                bands[int(he)] = (lo, hi, group["ts_utc"].max())
        hours = _day_hours([day], node)
        for ts, he in zip(hours["ts_utc"], hours["he_pt"], strict=True):
            if int(he) not in bands:
                continue
            lo, hi, last = bands[int(he)]
            rows.append((day, ts, lo, hi, last))
    if not rows:
        return _empty_bids()
    table = pd.DataFrame(rows, columns=["target_date", "ts_utc", "p10", "p90", "last_da"])
    hours = pd.DataFrame(
        {
            "node": node,
            "target_date": table["target_date"].to_numpy(),
            "ts_utc": pd.to_datetime(table["ts_utc"], utc=True).to_numpy(),
            "info_cutoff_utc": _cutoffs(table["target_date"]).to_numpy(),
            "forecast_issued_at_utc": pd.Series(
                pd.NaT, index=table.index, dtype="datetime64[ns, UTC]"
            ).to_numpy(),
            "info_max_da_ts_utc": pd.to_datetime(table["last_da"], utc=True).to_numpy(),
        }
    )
    return _two_sided(
        hours,
        supply_limit=table["p90"].to_numpy(dtype=float),
        demand_limit=table["p10"].to_numpy(dtype=float),
        strategy_id=NAIVE_BAND_STRATEGY,
        forecast_source="none",
        bid_mw=bid_mw,
    )


def always_supply_bids(days: Sequence[date], *, node: str, bid_mw: float = 1.0) -> pd.DataFrame:
    """One price-taking virtual supply bid (null limit) in every hour of every day."""
    hours = _day_hours(sorted(set(days)), node)
    if hours.empty:
        return _empty_bids()
    n = len(hours)
    return _typed(
        pd.DataFrame(
            {
                "strategy_id": ALWAYS_SUPPLY_STRATEGY,
                "forecast_source": "none",
                "node": node,
                "target_date": hours["target_date"].to_numpy(),
                "ts_utc": pd.to_datetime(hours["ts_utc"], utc=True).to_numpy(),
                "side": "supply",
                "bid_mw": float(bid_mw),
                "limit_price_usd_mwh": np.full(n, np.nan),
                "info_cutoff_utc": _cutoffs(hours["target_date"]).to_numpy(),
                "forecast_issued_at_utc": pd.Series(
                    pd.NaT, index=hours.index, dtype="datetime64[ns, UTC]"
                ).to_numpy(),
                "info_max_da_ts_utc": pd.Series(
                    pd.NaT, index=hours.index, dtype="datetime64[ns, UTC]"
                ).to_numpy(),
            }
        )
    )


def live_forecast_rows(issued: pd.DataFrame, node: str) -> pd.DataFrame:
    """Rows of position-eligible live issues: files that are not re-issue files, are complete
    (every expected hour present, every row with a UTC key), carry an issue stamp at or before
    the bid deadline of their target date, and were issued at horizon 1 (the Pacific date of the
    stamp is the day before delivery). Two k=2 weather snapshots exist, so a k=2 issue is
    possible and stays out of the k=1 books."""
    if issued.empty:
        return issued.iloc[0:0]
    df = issued[(issued["node"] == node) & ~issued["is_reissue_file"].astype(bool)].copy()
    df["issued_at_utc"] = pd.to_datetime(df["issued_at_utc"], utc=True)
    df = df[df["issued_at_utc"].notna()]
    if df.empty:
        return df
    deadline = _cutoffs(df["target_date"])
    issue_pt_date = df["issued_at_utc"].dt.tz_convert(MARKET_TZ).dt.date
    horizon = pd.Series(
        [(t - i).days for t, i in zip(df["target_date"], issue_pt_date, strict=True)],
        index=df.index,
    )
    complete = df.groupby("file_name")["ts_utc"].transform(lambda s: s.notna().all())
    keep = (
        (df["issued_at_utc"] <= deadline)
        & (horizon == 1)
        & (df["n_rows_in_file"] == df["expected_hours"])
        & complete
        & df["ts_utc"].notna()
    )
    return df[keep]


def replay_forecast_rows(replay: pd.DataFrame, node: str) -> pd.DataFrame:
    """Complete, out-of-sample k=1 replay days."""
    if replay.empty:
        return replay.iloc[0:0]
    keep = (
        (replay["node"] == node)
        & (replay["horizon_days"] == 1)
        & ~replay["in_sample"].astype(bool)
        & replay["is_complete_day"].astype(bool)
        & replay["ts_utc"].notna()
    )
    return replay[keep]


def baseline_days(ctx: BuildContext, lmp: pd.DataFrame | None) -> list[date]:
    """Complete Pacific days of the day-ahead cache on or after the first complete FMM day."""
    if lmp is None or lmp.empty:
        return []
    start = first_fmm_day(ctx)
    if start is None:
        return []
    return [d for d in complete_pt_days(lmp.index) if d >= start]


def build(ctx: BuildContext) -> list[FactResult]:
    strategies = read_seed("strategies", ctx)
    band = strategies[strategies["strategy_id"].isin(BAND_FADE_STRATEGIES)]
    forecasts = {
        "live": live_forecast_rows(read_parquet("issued_forecasts", ctx), ctx.node),
        "replay": replay_forecast_rows(read_parquet("replay_forecasts", ctx), ctx.node),
    }
    columns = ["node", "target_date", "ts_utc", "p10", "p50", "p90"]
    frames = []
    for _, row in band.iterrows():
        for source, fc in forecasts.items():
            extra = ["issued_at_utc"] if source == "live" else []
            frames.append(
                band_fade_bids(
                    fc[columns + extra],
                    k=float(row["band_k"]),
                    strategy_id=str(row["strategy_id"]),
                    forecast_source=source,
                )
            )
    lmp = est.load_cache(ctx.data_dir / f"lmp_{ctx.node}.csv")
    days = baseline_days(ctx, lmp)
    if days:
        frames.append(naive_band_bids(lmp["lmp"], days, node=ctx.node))
        frames.append(always_supply_bids(days, node=ctx.node))
    frames = [f for f in frames if not f.empty]
    if not frames:
        return [write_parquet("virtual_bids", None, ctx)]
    bids = pd.concat(frames, ignore_index=True)
    bids = bids.sort_values(["strategy_id", "forecast_source", "ts_utc", "side"]).reset_index(
        drop=True
    )
    return [write_parquet("virtual_bids", bids[COLUMNS], ctx)]
