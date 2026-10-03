"""Battery-dispatch fact step: the paper positions of the storage book.

For every `battery_assets` row the existing daily LP (`battery_sim.optimize_day`, reached through
`caiso_platform.battery_api`) is solved once per complete Pacific day on a decision price series,
and the hourly charge, discharge and state of charge are landed. The decision prices are what a
self-scheduling battery would have committed to before the bid deadline:

| strategy             | source   | decision prices                                        |
|----------------------|----------|--------------------------------------------------------|
| `perfect_foresight`  | `none`   | the actual day-ahead price: an upper bound, not a plan |
| `naive_recent`       | `none`   | the same Pacific clock hour on the day before          |
| `naive_weekly`       | `none`   | the same clock hour seven days before                  |
| `model_p50`          | `replay` | the forecaster's P50 on complete out-of-sample k=1 days|
| `model_p50`          | `live`   | the P50 of position-eligible live issues               |

The two naive series are `build_issue_lag_features(...)["lag_recent"].round(2)` at horizons 1
and 7, which is exactly how the forecaster's replay files carry them, so the storage book
reconciles to `battery_sim.run_sim` to the cent. Dollars are not computed here beyond the
per-day control total `settle_usd` (`battery_api.settle` on the actual day-ahead prices, null
while the day's prices are not all in the cache), which dbt reconciles its ledger against. A day
on which the LP sits idle keeps its rows and its control row: the daily table counts it.
"""

from __future__ import annotations

from collections.abc import Iterable

import numpy as np
import pandas as pd

from caiso_platform import battery_api, schemas
from caiso_platform import estimator_api as est
from caiso_platform.facts import bids
from caiso_platform.io import FactResult, read_parquet, write_parquet
from caiso_platform.paths import BuildContext
from caiso_platform.seeds import read_seed
from caiso_platform.timeutil import complete_pt_days, pt_day_hours_utc

TABLES = (
    "battery_dispatch",
    "battery_dispatch_control",
)

DISPATCH_COLUMNS = [
    "ts_utc",
    "target_date",
    "hour_seq",
    "decision_price_usd_mwh",
    "charge_mw",
    "discharge_mw",
    "soc_mwh",
]
ASSET_KEYS = {
    "power": "power_mw",
    "energy": "energy_mwh",
    "rte": "rte",
    "cycles": "cycles_per_day",
    "deg": "degradation_usd_mwh",
    "soc0": "soc0_frac",
}


def asset_params(row: pd.Series) -> dict:
    """`optimize_day` keyword arguments from a `battery_assets` seed row."""
    return {key: float(row[column]) for key, column in ASSET_KEYS.items()}


def dispatch_days(prices: pd.Series, asset: dict) -> pd.DataFrame:
    """One LP per complete, NaN-free Pacific day of `prices` (a UTC-hourly series). Returns one
    row per hour: `ts_utc, target_date, hour_seq, decision_price_usd_mwh, charge_mw,
    discharge_mw, soc_mwh`, the state of charge being the stored MWh at the end of the hour
    (`soc0 * energy + cumsum(sqrt(rte) * c - d / sqrt(rte))`). Hours with no dispatch are kept."""
    series = prices.sort_index()
    sq = float(np.sqrt(asset["rte"]))
    s0 = asset["soc0"] * asset["energy"]
    frames = []
    for day in complete_pt_days(series.index):
        hours = pt_day_hours_utc(day)
        p = series.reindex(hours).to_numpy(dtype=float)
        if np.isnan(p).any():
            continue
        c, d = battery_api.optimize_day(p, **asset)
        frames.append(
            pd.DataFrame(
                {
                    "ts_utc": hours,
                    "target_date": day,
                    "hour_seq": np.arange(1, len(hours) + 1, dtype=np.int32),
                    "decision_price_usd_mwh": p,
                    "charge_mw": c,
                    "discharge_mw": d,
                    "soc_mwh": s0 + np.cumsum(sq * c - d / sq),
                }
            )
        )
    if not frames:
        return pd.DataFrame(columns=DISPATCH_COLUMNS)
    return pd.concat(frames, ignore_index=True)[DISPATCH_COLUMNS]


def control_totals(dispatch: pd.DataFrame, actual: pd.Series, asset: dict) -> pd.DataFrame:
    """Per-day totals of a dispatch frame: hours, energy, and `settle_usd` =
    `battery_api.settle` on the actual day-ahead prices, null when the day's actual prices are
    not all in the cache. Days on which the LP dispatched nothing are present with zero
    energy."""
    rows = []
    for day, g in dispatch.groupby("target_date", sort=True):
        c = g["charge_mw"].to_numpy(dtype=float)
        d = g["discharge_mw"].to_numpy(dtype=float)
        da = actual.reindex(g["ts_utc"]).to_numpy(dtype=float)
        settle = None if np.isnan(da).any() else battery_api.settle(c, d, da, asset["deg"])
        rows.append(
            {
                "target_date": day,
                "n_hours": len(g),
                "charge_mwh": float(c.sum()),
                "discharge_mwh": float(d.sum()),
                "settle_usd": settle,
            }
        )
    out = pd.DataFrame(
        rows, columns=["target_date", "n_hours", "charge_mwh", "discharge_mwh", "settle_usd"]
    )
    out["settle_usd"] = out["settle_usd"].astype(float)
    return out


def decision_series(ctx: BuildContext, lmp: pd.DataFrame) -> Iterable[tuple[str, str, pd.Series]]:
    """(strategy_id, forecast_source, decision prices) for every storage strategy."""
    actual = lmp["lmp"]
    yield "perfect_foresight", "none", actual
    for strategy, horizon in (("naive_recent", 1), ("naive_weekly", 7)):
        lagged = est.build_issue_lag_features(lmp, lmp.index, horizon)["lag_recent"].round(2)
        yield strategy, "none", lagged
    replay = bids.replay_forecast_rows(read_parquet("replay_forecasts", ctx), ctx.node)
    yield "model_p50", "replay", _p50_series(replay)
    live = bids.live_forecast_rows(read_parquet("issued_forecasts", ctx), ctx.node)
    yield "model_p50", "live", _p50_series(live)


def _p50_series(rows: pd.DataFrame) -> pd.Series:
    if rows.empty:
        return pd.Series(dtype=float, index=pd.DatetimeIndex([], tz="UTC"))
    ts = pd.DatetimeIndex(pd.to_datetime(rows["ts_utc"], utc=True))
    return pd.Series(rows["p50"].to_numpy(dtype=float), index=ts).sort_index()


def _typed_dispatch(frame: pd.DataFrame) -> pd.DataFrame:
    out = frame.copy()
    out["ts_utc"] = pd.to_datetime(out["ts_utc"], utc=True)
    out["hour_seq"] = out["hour_seq"].astype("Int32")
    for column in ("decision_price_usd_mwh", "charge_mw", "discharge_mw", "soc_mwh"):
        out[column] = out[column].astype(float)
    return out[schemas.column_names("battery_dispatch")]


def _typed_control(frame: pd.DataFrame) -> pd.DataFrame:
    out = frame.copy()
    out["n_hours"] = out["n_hours"].astype("Int32")
    for column in schemas.column_names("battery_dispatch_control")[5:]:
        out[column] = out[column].astype(float)
    return out[schemas.column_names("battery_dispatch_control")]


def build(ctx: BuildContext) -> list[FactResult]:
    assets = read_seed("battery_assets", ctx)
    lmp = est.load_cache(ctx.data_dir / f"lmp_{ctx.node}.csv")
    dispatches: list[pd.DataFrame] = []
    controls: list[pd.DataFrame] = []
    if lmp is not None and not lmp.empty:
        series = list(decision_series(ctx, lmp))
        for _, row in assets.iterrows():
            asset = asset_params(row)
            # The six parameters are stamped on every control row, so a reader of the
            # warehouse can see what was simulated without the seed (a test keeps them equal).
            stamped = {column: asset[key] for key, column in ASSET_KEYS.items()}
            for strategy_id, source, prices in series:
                dispatch = dispatch_days(prices, asset)
                if dispatch.empty:
                    continue
                ids = {
                    "asset_id": str(row["asset_id"]),
                    "strategy_id": strategy_id,
                    "forecast_source": source,
                }
                dispatches.append(dispatch.assign(node=str(row["node"]), **ids))
                controls.append(
                    control_totals(dispatch, lmp["lmp"], asset).assign(**ids, **stamped)
                )
    if not dispatches:
        return [write_parquet(table, None, ctx) for table in TABLES]
    dispatch = _typed_dispatch(pd.concat(dispatches, ignore_index=True))
    control = _typed_control(pd.concat(controls, ignore_index=True))
    key = ["asset_id", "strategy_id", "forecast_source"]
    dispatch = dispatch.sort_values([*key, "ts_utc"]).reset_index(drop=True)
    control = control.sort_values([*key, "target_date"]).reset_index(drop=True)
    return [
        write_parquet("battery_dispatch", dispatch, ctx),
        write_parquet("battery_dispatch_control", control, ctx),
    ]
