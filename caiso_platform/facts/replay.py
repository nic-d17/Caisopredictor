"""Replay fact step: runs the forecaster's own replay command for every horizon.

The forecaster is run as a subprocess through its real CLI, so no estimator logic is duplicated
here and the replay CSV keeps the schema battery_sim.py already reads. The output is a
deterministic function of the committed caches and bundles; the landing step
(`facts.forecasts.land_replay`) turns it into a typed table with a UTC key.
"""

from __future__ import annotations

import subprocess
from datetime import date

import pandas as pd

from caiso_platform import estimator_api
from caiso_platform.io import FactResult
from caiso_platform.paths import BuildContext

# Pinned: the walk-forward layer cold-starts at the replay start, so output depends on it.
REPLAY_START = date(2026, 3, 1)
REPLAY_HORIZONS = (1, 2, 3, 4, 5, 6, 7)


def replay_dir(ctx: BuildContext):
    return ctx.derived_dir / "replay"


def last_price_day(ctx: BuildContext) -> date:
    """The last Pacific date with any DA price: the replay's inclusive end. Its last day is
    partial by construction (the cache ends at a UTC midnight); the landing step flags it."""
    lmp = estimator_api.load_cache(ctx.data_dir / f"lmp_{ctx.node}.csv")
    if lmp is None or lmp.empty:
        raise FileNotFoundError(f"no DA price cache for {ctx.node} under {ctx.data_dir}")
    return lmp.index.max().tz_convert(estimator_api.LA_TZ).date()


def _summary_line(stdout: str) -> str | None:
    for line in stdout.splitlines():
        if line.startswith("[replay] out-of-sample"):
            return line
    return None


def build(ctx: BuildContext) -> list[FactResult]:
    end = last_price_day(ctx)
    out = replay_dir(ctx)
    out.mkdir(parents=True, exist_ok=True)
    # A stale file from a previous window would be landed next to the fresh ones.
    for old in out.glob("replay_k*.csv"):
        old.unlink()
    results = []
    for k in REPLAY_HORIZONS:
        argv = (
            "--node", ctx.node,
            "--data-dir", str(ctx.data_dir),
            "--model-dir", str(ctx.models_dir),
            "--out-dir", str(out),
            "replay", "--start", REPLAY_START.isoformat(), "--end", end.isoformat(), "--k", str(k),
        )  # fmt: skip
        try:
            proc = estimator_api.run_cli(*argv, ctx=ctx)
        except subprocess.CalledProcessError as e:
            tail = "\n".join((e.stderr or "").splitlines()[-15:])
            raise RuntimeError(f"replay k={k} failed (exit {e.returncode}):\n{tail}") from e
        print(f"[replay] k={k}: {_summary_line(proc.stdout) or 'no out-of-sample summary'}")
        path = out / f"replay_k{k}_{REPLAY_START.isoformat()}_{end.isoformat()}.csv"
        n_rows = len(pd.read_csv(path, usecols=["date"]))
        results.append(FactResult(f"replay_k{k}", str(path), n_rows, None, None))
    return results
