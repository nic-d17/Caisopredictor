"""Atomic file writers.

Every platform output is written to a temp file and moved into place, so a reader (dbt, a test,
the next step) never sees a half-written file. (The module name shadows nothing in practice: the
standard library's `io` is imported at interpreter start, before any sys.path entry is consulted.)
"""

from __future__ import annotations

import json
import os
import subprocess
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path

import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq

from caiso_platform import schemas
from caiso_platform.paths import BuildContext


@dataclass(frozen=True)
class FactResult:
    table: str
    path: str
    rows: int
    min_ts_utc: str | None
    max_ts_utc: str | None


@dataclass(frozen=True)
class UpsertStats:
    rows_before: int
    rows_after: int
    rows_added: int
    rows_changed: int


def write_parquet(table: str, df: pd.DataFrame | None, ctx: BuildContext) -> FactResult:
    """Write one derived fact table. Column set, order and types come from the registry: a frame
    with missing, extra or reordered columns is refused. `df=None` writes an empty, correctly
    typed file, which is what keeps the dbt project buildable before a producer exists."""
    rel = schemas.DERIVED[table][0]
    schema = schemas.arrow_schema(table)
    names = schemas.column_names(table)
    if df is None:
        tbl = schema.empty_table()
    else:
        if list(df.columns) != names:
            raise ValueError(f"{table}: columns {list(df.columns)} do not match registry {names}")
        tbl = pa.Table.from_pandas(df, schema=schema, preserve_index=False)
    path = ctx.derived_dir / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    pq.write_table(tbl, tmp)
    os.replace(tmp, path)
    lo = hi = None
    if "ts_utc" in names and tbl.num_rows:
        ts = tbl.column("ts_utc").to_pandas().dropna()
        if len(ts):
            lo, hi = ts.min().isoformat(), ts.max().isoformat()
    return FactResult(table, str(path), tbl.num_rows, lo, hi)


def read_parquet(table: str, ctx: BuildContext) -> pd.DataFrame:
    return pq.read_table(ctx.derived_dir / schemas.DERIVED[table][0]).to_pandas()


def atomic_write_csv(df: pd.DataFrame, path: Path, *, index: bool = False) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    df.to_csv(tmp, index=index)
    os.replace(tmp, path)


def upsert_csv(
    path: Path, new: pd.DataFrame, key: Sequence[str], *, compare: Sequence[str] | None = None
) -> UpsertStats:
    """Keyed upsert: rows of `new` replace rows with the same key, the result is sorted by key
    and written atomically. Idempotent by construction. Key columns must already be strings in
    the file's own format (the existing file is read with string keys). `compare` names the
    columns that decide whether a replaced row counts as changed (default: every non-key
    column); pass the value columns when the frame also carries a fetch timestamp."""
    key = list(key)
    new = new.astype({k: str for k in key}).drop_duplicates(subset=key, keep="last")
    if path.exists():
        old = pd.read_csv(path, dtype={k: str for k in key})
        if list(old.columns) != list(new.columns):
            raise ValueError(f"{path}: header {list(old.columns)} != {list(new.columns)}")
    else:
        old = new.iloc[0:0]
    cols = [c for c in new.columns if c not in key] if compare is None else list(compare)
    old_k, new_k = old.set_index(key), new.set_index(key)
    both = old_k.index.intersection(new_k.index)
    a, b = old_k.loc[both, cols], new_k.loc[both, cols]
    changed = int((~((a == b) | (a.isna() & b.isna()))).any(axis=1).sum())
    out = pd.concat([old_k.drop(index=both), new_k]).sort_index().reset_index()
    atomic_write_csv(out[list(new.columns)], path)
    return UpsertStats(len(old), len(out), len(out) - len(old), changed)


def _git_sha(root: Path) -> str | None:
    try:
        out = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=root, capture_output=True, text=True, check=True
        )
    except (OSError, subprocess.CalledProcessError):
        return None
    return out.stdout.strip()


def _write_json(path: Path, body: dict) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(body, indent=2) + "\n")
    os.replace(tmp, path)
    return path


def manifest_path(ctx: BuildContext) -> Path:
    return ctx.derived_dir / "_manifest.json"


def write_manifest(
    results: Sequence[FactResult],
    ctx: BuildContext,
    *,
    step_seconds: Mapping[str, float] | None = None,
) -> Path:
    """What the derived facts were built from: one JSON next to them, read by the report.
    `step_seconds` holds the wall time of every build step so far; dbt_build adds its own and
    `build_seconds` is their sum, which is the figure published as the clean-clone build time."""
    seconds = dict(step_seconds or {})
    body = {
        "git_sha": _git_sha(ctx.repo_root),
        "built_at_utc": pd.Timestamp.now(tz="UTC").isoformat(),
        "tables": [asdict(r) for r in results],
        "step_seconds": seconds,
        "build_seconds": round(sum(seconds.values()), 3),
    }
    return _write_json(manifest_path(ctx), body)


def update_manifest(ctx: BuildContext, *, step_seconds: Mapping[str, float]) -> Path:
    """Merge more step timings into an existing manifest (dbt steps after the fact steps)."""
    path = manifest_path(ctx)
    body = json.loads(path.read_text()) if path.exists() else {"tables": [], "step_seconds": {}}
    body.setdefault("step_seconds", {}).update(step_seconds)
    body["build_seconds"] = round(sum(body["step_seconds"].values()), 3)
    return _write_json(path, body)
