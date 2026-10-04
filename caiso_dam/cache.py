"""The CSV cache helpers shared by every fetcher and reader. A cache file is indexed by `ts_utc`;
`_save_cache` rewrites it whole and `_load_cache` returns it sorted on a UTC index, or None when the
file does not exist. `load_cache` is the public name the analytics scripts use."""

from __future__ import annotations

from pathlib import Path

import pandas as pd


# ---------------------------------------------------------------------------
# Small cache helpers (CSV keeps dependencies light)
# ---------------------------------------------------------------------------

def _save_cache(df: pd.DataFrame, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    df.to_csv(path, index_label="ts_utc")


def load_cache(path: Path) -> pd.DataFrame | None:
    """Public alias used by battery_sim.py (library consumers)."""
    return _load_cache(path)


def _load_cache(path: Path) -> pd.DataFrame | None:
    if not path.exists():
        return None
    df = pd.read_csv(path, index_col="ts_utc")
    df.index = pd.to_datetime(df.index, utc=True)
    return df.sort_index()
