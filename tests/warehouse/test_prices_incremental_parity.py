"""The incremental price store equals a full refresh after a simulated backfill: an older
tranche landed with a later fetch stamp and one corrected row, built through the incremental
path, must match a `--full-refresh` build row for row (count and price checksums)."""

import dataclasses
import json
import shutil

import pandas as pd
import pytest

from caiso_platform import build
from caiso_platform.ingest import fmm

pytestmark = pytest.mark.warehouse

FIRST_STAMP = "2026-09-01 21:30:00+00:00"
LATER_STAMP = "2026-09-20 21:30:00+00:00"
CORRECTED_TS = "2026-02-10 12:00:00+00:00"


def _lake(tmp_path, ctx):
    """A temporary lake holding only February and March 2026 of the committed FMM file."""
    rows = fmm.read_rows(ctx.lake_raw_dir / "fmm_lmp" / ctx.node)
    rows = rows[rows["ts_utc"].str.startswith(("2026-02", "2026-03"))].copy()
    rows["fetched_at_utc"] = FIRST_STAMP
    lake = tmp_path / "lake"
    node_dir = lake / "fmm_lmp" / ctx.node
    node_dir.mkdir(parents=True)
    rows.to_csv(node_dir / "2026.csv", index=False)
    return lake, node_dir


def _build(ctx, tmp_path, label, *extra):
    target = tmp_path / f"target_{label}"
    rc = build.dbt_build(
        ctx,
        select=["+fct_fmm_prices_15min"],
        extra_args=["--indirect-selection", "cautious", "--target-path", str(target), *extra],
    )
    assert rc == 0, f"dbt build failed ({label})"
    results = json.loads((target / "run_results.json").read_text())["results"]
    statuses = {r["unique_id"].rsplit(".", 1)[-1]: r["status"] for r in results}
    assert statuses["prices__fmm_15min_matches_files"] == "pass", label
    return statuses


def _summary(path):
    import duckdb

    con = duckdb.connect(str(path), read_only=True)
    try:
        return (
            con.sql(
                "select count(*) as n, "
                "sum(lmp_usd_mwh) as lmp, sum(mce_usd_mwh) as mce, sum(mcc_usd_mwh) as mcc, "
                "sum(mcl_usd_mwh) as mcl, sum(mghg_usd_mwh) as mghg, "
                "count(*) filter (where price_status = 'final') as final, "
                "max(fetched_at_utc) as watermark "
                "from marts.fct_fmm_prices_15min"
            )
            .df()
            .iloc[0]
        )
    finally:
        con.close()


def test_incremental_build_equals_a_full_refresh_after_a_backfill(warehouse, tmp_path):
    lake, node_dir = _lake(tmp_path, warehouse.ctx)
    ctx = dataclasses.replace(
        warehouse.ctx,
        lake_raw_dir=lake,
        derived_dir=tmp_path / "derived",
        duckdb_path=tmp_path / "incremental.duckdb",
    )
    _build(ctx, tmp_path, "first")
    first = _summary(ctx.duckdb_path)
    assert first["n"] == (28 + 31) * 96

    # The backfill lands January (older, with a later stamp) and corrects one February price.
    committed = fmm.read_rows(warehouse.ctx.lake_raw_dir / "fmm_lmp" / warehouse.ctx.node)
    january = committed[committed["ts_utc"].str.startswith("2026-01")].copy()
    january["fetched_at_utc"] = LATER_STAMP
    table = pd.read_csv(node_dir / "2026.csv", dtype={"ts_utc": str, "fetched_at_utc": str})
    hit = table["ts_utc"] == CORRECTED_TS
    assert hit.sum() == 1
    table.loc[hit, ["lmp", "mce"]] += 5.0
    table.loc[hit, "fetched_at_utc"] = LATER_STAMP
    merged = pd.concat([january, table]).sort_values("ts_utc")
    merged.to_csv(node_dir / "2026.csv", index=False)

    statuses = _build(ctx, tmp_path, "incremental")
    incremental = _summary(ctx.duckdb_path)
    assert incremental["n"] == first["n"] + 31 * 96
    assert incremental["lmp"] == pytest.approx(first["lmp"] + january["lmp"].sum() + 5.0)

    full_ctx = dataclasses.replace(ctx, duckdb_path=tmp_path / "full.duckdb")
    shutil.copyfile(ctx.duckdb_path, full_ctx.duckdb_path)
    _build(full_ctx, tmp_path, "full", "--full-refresh")
    full = _summary(full_ctx.duckdb_path)
    for column in ("n", "final"):
        assert incremental[column] == full[column], column
    for column in ("lmp", "mce", "mcc", "mcl", "mghg"):
        assert incremental[column] == pytest.approx(full[column], abs=1e-6), column
    assert pd.Timestamp(incremental["watermark"]) == pd.Timestamp(full["watermark"])
    assert statuses["fct_fmm_prices_15min"] == "success"
