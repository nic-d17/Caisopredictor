"""`evaluate`: score one saved forecast against the published day-ahead prices. A forecast issued by
the bid deadline, or one without an issue stamp, is recorded in `scorecard.csv`; a later one in
`reissues.csv`."""

from __future__ import annotations

from datetime import date, timedelta
from pathlib import Path

import numpy as np
import pandas as pd

from caiso_dam.config import LA_TZ, DEFAULT_NODE
from caiso_dam.cache import _load_cache
from caiso_dam.oasis import fetch_dam_lmp


def cmd_evaluate(args) -> None:
    """Score a saved forecast CSV against published DAM actuals for one delivery date."""
    data_dir, out_dir = Path(args.data_dir), Path(args.out_dir)
    node = args.node
    if args.date:
        target = date.fromisoformat(args.date)
    else:
        target = (pd.Timestamp.now(tz=LA_TZ) + pd.Timedelta(days=1)).date()

    fc_path = out_dir / f"dam_{node}_{target}.csv"
    if not fc_path.exists():
        raise SystemExit(f"No saved forecast at {fc_path}. Run `predict --date {target}` first.")
    fc = pd.read_csv(fc_path)

    # Live-at-issue rule: the DAM bid deadline for delivery day T is 10:00 PT
    # on T-1. Forecasts issued later are re-issues (e.g. under a newer model)
    # and go to forecasts/reissues.csv, never scorecard.csv. Pre-provenance
    # CSVs are treated as live with generation 'untagged'.
    model_gen, issued_live = "untagged", True
    if "issued_at_utc" in fc.columns:
        model_gen = str(fc.get("model_gen", pd.Series(["untagged"])).iloc[0])
        issued_at = pd.Timestamp(fc["issued_at_utc"].iloc[0])
        deadline = pd.Timestamp(f"{target - timedelta(days=1)} 10:00", tz=LA_TZ)
        issued_live = issued_at <= deadline

    if _load_cache(data_dir / f"lmp_{node}.csv") is None:
        raise SystemExit("No LMP cache. Run `fetch` first.")
    print("[evaluate] refreshing DAM LMP cache for actuals")
    try:
        # Through target+2 (exclusive UTC midnight): the last PT hours of the
        # delivery day carry UTC stamps on target+1. OASIS omits unpublished
        # intervals, so over-asking is harmless.
        lmp = fetch_dam_lmp(node, target - timedelta(days=1), target + timedelta(days=2), data_dir)
    except Exception as e:  # noqa: BLE001 - cached prices may already cover the day
        print(f"[evaluate] WARNING: LMP refresh failed ({e}); using cached prices")
        lmp = _load_cache(data_dir / f"lmp_{node}.csv")

    s = lmp["lmp"]
    pt_idx = s.index.tz_convert(LA_TZ)
    mask = np.array(pt_idx.date) == target
    if not mask.any():
        raise SystemExit(
            f"No DAM actuals for {target} yet. CAISO publishes day D around 13:00 PT "
            f"on D-1; try again after that."
        )
    # Align positionally, not on he_pt: both frames are chronological over the
    # same PT day, and he_pt duplicates on the DST fall-back day (25 hours,
    # two HE 2 rows) would turn a keyed merge into a cartesian join.
    actual = s.to_numpy()[mask]
    if len(actual) != len(fc):
        raise SystemExit(
            f"Actuals incomplete for {target}: {len(actual)} of {len(fc)} hours "
            f"published. CAISO publishes day D around 13:00 PT on D-1; try again after that."
        )
    joined = fc.copy()
    joined["actual"] = actual

    joined["err"] = joined["actual"] - joined["p50"]
    joined["in_band"] = (joined["actual"] >= joined["p10"]) & (joined["actual"] <= joined["p90"])
    print(f"\nScorecard {node} {target} (DAM actual vs forecast, $/MWh)\n")
    print(joined[["he_pt", "p10", "p50", "p90", "actual", "err", "in_band"]].to_string(index=False))
    mae = float(joined["err"].abs().mean())
    bias = float((joined["p50"] - joined["actual"]).mean())
    hit = float(joined["in_band"].mean())
    print(
        f"\n[evaluate] {target}: MAE {mae:.2f} | bias {bias:+.2f} "
        f"| band hit rate {hit:.0%} ({int(joined['in_band'].sum())}/{len(joined)})"
    )

    rows = joined[["he_pt", "p10", "p50", "p90", "actual"]].copy()
    rows.insert(0, "model_gen", model_gen)
    rows.insert(0, "node", node)
    rows.insert(0, "date", str(target))
    if not issued_live:
        # Re-issue: record for the cross-generation comparison table only.
        ri_path = out_dir / "reissues.csv"
        if ri_path.exists():
            old = pd.read_csv(ri_path, dtype={"date": str})
            keep = ((old["date"] != str(target)) | (old["node"] != node)
                    | (old["model_gen"] != model_gen))
            rows = pd.concat([old[keep], rows], ignore_index=True)
        rows = rows.sort_values(["date", "node", "model_gen", "he_pt"], kind="stable")
        rows.to_csv(ri_path, index=False)
        print(f"[evaluate] forecast was issued after the bid deadline (re-issue under "
              f"{model_gen}); recorded to {ri_path}, scorecard untouched")
        return

    # Append to the running scorecard; rerunning a (date, node) replaces its rows.
    sc_path = out_dir / "scorecard.csv"
    if sc_path.exists():
        old = pd.read_csv(sc_path, dtype={"date": str})
        if "node" not in old.columns:  # scorecards from before the node column
            old.insert(1, "node", DEFAULT_NODE)
        if "model_gen" not in old.columns:  # scorecards from before provenance
            old.insert(2, "model_gen", "untagged")
        keep = (old["date"] != str(target)) | (old["node"] != node)
        rows = pd.concat([old[keep], rows], ignore_index=True)
    rows = rows.sort_values(["date", "node", "he_pt"], kind="stable")
    rows.to_csv(sc_path, index=False)
    print(f"[evaluate] scorecard updated -> {sc_path} ({len(rows)} rows)")
