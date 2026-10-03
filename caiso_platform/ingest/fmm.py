"""Fifteen-minute market (FMM) prices from OASIS: one request, a parser, a year-routed upsert.

OASIS report `PRC_RTPD_LMP` version 3 for a single node returns one CSV with five rows per
fifteen-minute interval, one per `LMP_TYPE` (`LMP, MCE, MCC, MCL, MGHG`), grouped by component
and not time-sorted; the price column is `PRC`. Everything is keyed on `INTERVALSTARTTIME_GMT`:
`OPR_DT`, `OPR_HR` and `OPR_INTERVAL` are labels and `GROUP` means different things in different
reports. The parser keeps all four components because `LMP = MCE + MCC + MCL + MGHG` holds on
every published interval, which makes the identity a parse check: an interval that lacks a
component or breaks the identity is quarantined, not stored.
"""

from __future__ import annotations

from datetime import date, datetime
from pathlib import Path

import pandas as pd

from caiso_platform import estimator_api as est
from caiso_platform import schemas
from caiso_platform.io import UpsertStats, upsert_csv

FMM_PARAMS = {"queryname": "PRC_RTPD_LMP", "market_run_id": "RTPD", "version": "3"}
COMPONENTS = {"LMP": "lmp", "MCE": "mce", "MCC": "mcc", "MCL": "mcl", "MGHG": "mghg"}
VALUE_COLUMNS = ("PRC", "VALUE", "MW")  # FMM, RTD and HASP/DAM name the price column differently
# Components are published with four or five decimals, so the identity closes to 1e-4 at the
# four-digit prices of a spike; the residual is rounded to the published precision before the
# comparison, or floating-point representation alone would refuse an interval at exactly 1e-4.
IDENTITY_TOLERANCE = 1e-4
RESIDUAL_DECIMALS = 6
TS_FORMAT = "%Y-%m-%d %H:%M:%S+00:00"  # the file format of every ts_utc in the repository
RAW = schemas.RAW["fmm_lmp"]
PRICE_COLUMNS = tuple(COMPONENTS.values())


def format_ts(ts: pd.Series | pd.DatetimeIndex) -> pd.Series:
    """UTC instants in the file's own string format."""
    return pd.Series(pd.DatetimeIndex(ts).tz_convert("UTC").strftime(TS_FORMAT))


def parse_fmm(raw: pd.DataFrame) -> tuple[pd.DataFrame, pd.DataFrame]:
    """(rows, quarantined) from one OASIS payload.

    `rows` has the columns `ts_utc` (file format), `lmp, mce, mcc, mcl, mghg`, is sorted and
    unique on `ts_utc`. `quarantined` holds the intervals refused, with the same columns plus
    `reason`. A duplicated (interval, component) pair keeps its last occurrence.
    """
    value_col = next((c for c in VALUE_COLUMNS if c in raw.columns), None)
    needed = {"INTERVALSTARTTIME_GMT", "LMP_TYPE"}
    if value_col is None or not needed <= set(raw.columns):
        raise ValueError(f"unexpected OASIS columns: {list(raw.columns)}")
    df = pd.DataFrame(
        {
            "ts": pd.to_datetime(raw["INTERVALSTARTTIME_GMT"], utc=True),
            "component": raw["LMP_TYPE"].astype(str).map(COMPONENTS),
            "value": pd.to_numeric(raw[value_col], errors="coerce"),
        }
    ).dropna(subset=["component"])
    df = df.drop_duplicates(subset=["ts", "component"], keep="last")
    wide = df.pivot(index="ts", columns="component", values="value").sort_index()
    for col in PRICE_COLUMNS:
        if col not in wide.columns:
            wide[col] = float("nan")
    wide = wide[list(PRICE_COLUMNS)].astype(float)
    wide.columns.name = None

    missing = wide.isna().to_numpy()
    residual = (wide["lmp"] - wide[["mce", "mcc", "mcl", "mghg"]].sum(axis=1)).abs().to_numpy()
    reasons = []
    for lacks, off in zip(missing, residual, strict=True):
        if lacks.any():
            absent = ", ".join(c for c, m in zip(PRICE_COLUMNS, lacks, strict=True) if m)
            reasons.append(f"missing component(s): {absent}")
        elif round(off, RESIDUAL_DECIMALS) > IDENTITY_TOLERANCE:
            reasons.append(f"identity off by {off:.5f}")
        else:
            reasons.append("")
    bad = pd.Series([r != "" for r in reasons], index=wide.index).to_numpy()

    out = wide.reset_index()
    out.insert(0, "ts_utc", format_ts(out.pop("ts")))
    rows = out[~bad].reset_index(drop=True)
    quarantined = out[bad].reset_index(drop=True)
    quarantined["reason"] = [r for r in reasons if r]
    return rows, quarantined


def fetch_window(
    start: date, end: date, *, node: str = est.DEFAULT_NODE, chunk=None
) -> pd.DataFrame:
    """One OASIS request for [start, end) at UTC midnights, parsed. The intervals the parser
    refused travel with the result as `rows.attrs["quarantined"]` (a dict of columns, which
    `quarantine_of` turns back into a frame) so the ingest core can count and land them; a
    plain consumer can ignore the attribute. `chunk` is the request function (default: the
    forecaster's `_oasis_chunk`, four attempts, 600 s timeout)."""
    chunk = chunk or est.oasis_chunk
    rows, quarantined = parse_fmm(chunk({**FMM_PARAMS, "node": node}, start, end))
    rows.attrs["quarantined"] = quarantined.to_dict("list")
    return rows


def quarantine_of(rows: pd.DataFrame) -> pd.DataFrame:
    """The intervals a fetch refused, as a frame with a `reason` column (empty for a fetcher
    that quarantines nothing)."""
    found = rows.attrs.get("quarantined")
    if not found:
        return rows.iloc[0:0].assign(reason=pd.Series(dtype=str))
    return pd.DataFrame(found)


def year_files(directory: Path) -> list[Path]:
    """The `<UTC year>.csv` files of a node directory, oldest first."""
    if not directory.is_dir():
        return []
    return sorted(p for p in directory.glob("*.csv") if p.stem.isdigit() and len(p.stem) == 4)


def read_rows(directory: Path) -> pd.DataFrame:
    """Every row of a node directory, with string keys as the files hold them, in file order."""
    frames = [
        pd.read_csv(p, dtype={"ts_utc": str, "fetched_at_utc": str}) for p in year_files(directory)
    ]
    if not frames:
        return pd.DataFrame(columns=list(RAW.columns))
    return pd.concat(frames, ignore_index=True)[list(RAW.columns)]


def upsert_rows(directory: Path, rows: pd.DataFrame, *, fetched_at: datetime) -> UpsertStats:
    """Route parsed rows to `<UTC year>.csv` by the year of `ts_utc`, stamp `fetched_at_utc`
    (second resolution) on each, and upsert on the registry key. Rows of the fetch win; a row
    counts as changed only when a price component differs, not when the stamp moves."""
    stamp = pd.Timestamp(fetched_at)
    stamp = stamp.tz_localize("UTC") if stamp.tzinfo is None else stamp.tz_convert("UTC")
    stamped = rows[["ts_utc", *PRICE_COLUMNS]].copy()
    stamped["fetched_at_utc"] = stamp.floor("s").strftime(TS_FORMAT)
    stamped = stamped[list(RAW.columns)]
    directory.mkdir(parents=True, exist_ok=True)
    before = after = added = changed = 0
    for year, part in stamped.groupby(stamped["ts_utc"].str[:4], sort=True):
        stats = upsert_csv(directory / f"{year}.csv", part, RAW.key, compare=list(PRICE_COLUMNS))
        before += stats.rows_before
        after += stats.rows_after
        added += stats.rows_added
        changed += stats.rows_changed
    return UpsertStats(before, after, added, changed)
