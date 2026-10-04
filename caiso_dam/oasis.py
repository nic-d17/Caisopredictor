"""CAISO OASIS ingest: one SingleZip request with retries, the five CSV parsers, and the chunked,
throttled download that extends a cache from its last row. Each public fetcher (`fetch_dam_lmp`,
`fetch_gas_prices`, `fetch_ghg_prices`, `fetch_load_forecast`, `fetch_ren_forecast`) owns one cache
file in the data directory. A request makes up to four attempts with a growing back-off, and the
download pauses between the chunks of one dataset."""

from __future__ import annotations

import io
import time
import zipfile
from datetime import date, timedelta
from pathlib import Path

import numpy as np
import pandas as pd

from caiso_dam.config import GAS_FUEL_REGIONS, OASIS_URL, OASIS_CHUNK_DAYS, OASIS_SLEEP_SECONDS
from caiso_dam.cache import _save_cache, _load_cache
from caiso_dam.session import SESSION


# ---------------------------------------------------------------------------
# CAISO OASIS: historical DAM LMPs
# ---------------------------------------------------------------------------

def _oasis_chunk(extra_params: dict, start_d: date, end_d: date) -> pd.DataFrame:
    """One OASIS request, [start_d, end_d) in UTC. Returns the raw CSV frame."""
    params = {
        "startdatetime": f"{start_d:%Y%m%d}T00:00-0000",
        "enddatetime": f"{end_d:%Y%m%d}T00:00-0000",
        "resultformat": "6",
        **extra_params,
    }
    last_err: Exception | None = None
    for attempt in range(4):
        try:
            # Reports for older data (near the ~39-month retention edge) are
            # generated on demand server-side and can take 2-3 minutes.
            r = SESSION.get(OASIS_URL, params=params, timeout=600)
            r.raise_for_status()
            zf = zipfile.ZipFile(io.BytesIO(r.content))
            name = zf.namelist()[0]
            if name.lower().endswith(".xml"):
                snippet = zf.read(name)[:400].decode(errors="replace")
                raise RuntimeError(f"OASIS returned an error document: {snippet}")
            return pd.read_csv(zf.open(name))
        except Exception as e:  # noqa: BLE001 - retry on anything, OASIS is flaky
            last_err = e
            if attempt < 3:
                time.sleep(10 * (attempt + 1))
    raise RuntimeError(f"OASIS request failed after retries: {last_err}")


def _parse_oasis_lmp(raw: pd.DataFrame) -> pd.DataFrame:
    """Extract total LMP and congestion (MCC) series (UTC index) from a PRC_LMP CSV."""
    value_col = next((c for c in ("MW", "VALUE", "PRC") if c in raw.columns), None)
    if value_col is None or "INTERVALSTARTTIME_GMT" not in raw.columns:
        raise RuntimeError(f"Unexpected OASIS CSV columns: {list(raw.columns)}")
    out = {}
    for lmp_type, item, col in (("LMP", "LMP_PRC", "lmp"), ("MCC", "LMP_CONG_PRC", "mcc")):
        if "LMP_TYPE" in raw.columns:
            df = raw[raw["LMP_TYPE"] == lmp_type]
        else:
            df = raw[raw["XML_DATA_ITEM"].astype(str).str.contains(item)]
        ts = pd.to_datetime(df["INTERVALSTARTTIME_GMT"], utc=True)
        s = pd.Series(pd.to_numeric(df[value_col], errors="coerce").values, index=ts, name=col)
        out[col] = s[~s.index.duplicated(keep="last")].sort_index()
    return pd.DataFrame(out)


def _fetch_oasis_cached(
    cache: Path, extra_params: dict, parse, start: date, end: date, label: str
) -> pd.DataFrame:
    """Chunked/throttled OASIS download for [start, end), incrementally extending
    the local cache. `parse` maps a raw OASIS CSV frame to a UTC-indexed frame."""
    existing = _load_cache(cache)
    fetch_from = start
    if existing is not None and len(existing):
        # Always resume from the cache end, even if `start` is later: skipping
        # ahead would save a series with an interior hole that incremental
        # fetches (which only ever extend forward) could never repair.
        fetch_from = (existing.index.max() + pd.Timedelta(hours=1)).date()
    if fetch_from >= end:
        print(f"[{label}] cache already covers through {existing.index.max():%Y-%m-%d %H:%M} UTC")
        return existing

    chunks = [] if existing is None else [existing]
    d = fetch_from
    n_req = int(np.ceil((end - fetch_from).days / OASIS_CHUNK_DAYS))
    i = 0
    while d < end:
        d2 = min(d + timedelta(days=OASIS_CHUNK_DAYS), end)
        i += 1
        print(f"[{label}] OASIS {d} -> {d2}  ({i}/{n_req})")
        chunks.append(parse(_oasis_chunk(extra_params, d, d2)))
        d = d2
        if d < end:
            time.sleep(OASIS_SLEEP_SECONDS)

    out = pd.concat(chunks).sort_index()
    out = out[~out.index.duplicated(keep="last")]
    _save_cache(out, cache)
    print(f"[{label}] cached {len(out):,} rows -> {cache}")
    return out


def fetch_dam_lmp(node: str, start: date, end: date, data_dir: Path) -> pd.DataFrame:
    """Download DAM LMPs for [start, end), incrementally extending the local cache."""
    params = {"queryname": "PRC_LMP", "market_run_id": "DAM", "node": node, "version": "12"}
    return _fetch_oasis_cached(
        data_dir / f"lmp_{node}.csv", params, _parse_oasis_lmp, start, end, "lmp",
    )


def _parse_gas(raw: pd.DataFrame) -> pd.DataFrame:
    df = raw[raw["FUEL_REGION_ID"].isin(GAS_FUEL_REGIONS)]
    ts = pd.to_datetime(df["INTERVALSTARTTIME_GMT"], utc=True)
    s = pd.Series(pd.to_numeric(df["PRC"], errors="coerce").values, index=ts)
    s = s.groupby(level=0).mean()  # average the two SoCal Citygate regions
    return s.sort_index().to_frame("gas")


def _parse_ghg(raw: pd.DataFrame) -> pd.DataFrame:
    ts = pd.to_datetime(raw["INTERVALSTARTTIME_GMT"], utc=True)
    s = pd.Series(pd.to_numeric(raw["GHG_PRC_IDX"], errors="coerce").values, index=ts, name="ghg")
    return s[~s.index.duplicated(keep="last")].sort_index().to_frame("ghg")


def fetch_gas_prices(start: date, end: date, data_dir: Path) -> pd.DataFrame:
    params = {"queryname": "PRC_FUEL", "version": "1",
              "fuel_region_id": ",".join(GAS_FUEL_REGIONS)}
    return _fetch_oasis_cached(data_dir / "gas_socal_citygate.csv", params,
                               _parse_gas, start, end, "gas")


def fetch_ghg_prices(start: date, end: date, data_dir: Path) -> pd.DataFrame:
    params = {"queryname": "PRC_GHG_ALLOWANCE", "version": "1"}
    return _fetch_oasis_cached(data_dir / "ghg_allowance.csv", params,
                               _parse_ghg, start, end, "ghg")


def _parse_load_fc(raw: pd.DataFrame) -> pd.DataFrame:
    df = raw[raw["TAC_AREA_NAME"] == "CA ISO-TAC"]
    ts = pd.to_datetime(df["INTERVALSTARTTIME_GMT"], utc=True)
    s = pd.Series(pd.to_numeric(df["MW"], errors="coerce").values, index=ts, name="load_fc")
    return s[~s.index.duplicated(keep="last")].sort_index().to_frame("load_fc")


def _parse_ren_fc(raw: pd.DataFrame) -> pd.DataFrame:
    df = raw[raw["TRADING_HUB"] == "SP15"]
    ts = pd.to_datetime(df["INTERVALSTARTTIME_GMT"], utc=True)
    out = {}
    for rtype, col in (("Solar", "solar_fc"), ("Wind", "wind_fc")):
        sub = df[df["RENEWABLE_TYPE"] == rtype]
        s = pd.Series(pd.to_numeric(sub["MW"], errors="coerce").values,
                      index=ts[df["RENEWABLE_TYPE"] == rtype], name=col)
        out[col] = s[~s.index.duplicated(keep="last")].sort_index()
    return pd.DataFrame(out)


def fetch_load_forecast(start: date, end: date, data_dir: Path) -> pd.DataFrame:
    params = {"queryname": "SLD_FCST", "version": "1", "market_run_id": "2DA"}
    return _fetch_oasis_cached(data_dir / "load_fc_2da.csv", params,
                               _parse_load_fc, start, end, "load_fc")


def fetch_ren_forecast(start: date, end: date, data_dir: Path) -> pd.DataFrame:
    params = {"queryname": "SLD_REN_FCST", "version": "1", "market_run_id": "DAM"}
    return _fetch_oasis_cached(data_dir / "ren_fc_dam_SP15.csv", params,
                               _parse_ren_fc, start, end, "ren_fc")
