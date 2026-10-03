"""The one seam between the platform and the forecaster.

Platform code imports forecaster names from here and nowhere else, and only names the
monolithic caiso_dam_estimator.py already exported. The platform therefore runs unchanged
whether that file is the monolith or the shim over the caiso_dam package.
"""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile

import caiso_dam_estimator as _est
from caiso_platform.paths import BuildContext, default_context

LA_TZ = _est.LA_TZ
DEFAULT_NODE = _est.DEFAULT_NODE
LOAD_CITIES = _est.LOAD_CITIES
WIND_SITES = _est.WIND_SITES
SOLAR_SITES = _est.SOLAR_SITES
OASIS_CHUNK_DAYS = _est.OASIS_CHUNK_DAYS
OASIS_SLEEP_SECONDS = _est.OASIS_SLEEP_SECONDS
ARCHIVE_LAG_DAYS = _est.ARCHIVE_LAG_DAYS
HISTFCST_LAG_DAYS = _est.HISTFCST_LAG_DAYS
PREVRUN_START = _est.PREVRUN_START
SESSION = _est.SESSION

load_cache = _est.load_cache
build_issue_lag_features = _est.build_issue_lag_features
select_issue_vintage = _est.select_issue_vintage
oasis_chunk = _est._oasis_chunk

fetch_dam_lmp = _est.fetch_dam_lmp
fetch_gas_prices = _est.fetch_gas_prices
fetch_ghg_prices = _est.fetch_ghg_prices
fetch_load_forecast = _est.fetch_load_forecast
fetch_ren_forecast = _est.fetch_ren_forecast
fetch_outages = _est.fetch_outages
fetch_weather_history = _est.fetch_weather_history
fetch_weather_histfcst = _est.fetch_weather_histfcst
fetch_weather_prevrun = _est.fetch_weather_prevrun


def run_cli(
    *argv: str, ctx: BuildContext | None = None, check: bool = True
) -> subprocess.CompletedProcess:
    """Run the forecaster CLI the way daily_loop does: `python -u caiso_dam_estimator.py ...`
    with cwd = repo root. Global flags (--data-dir, --model-dir, --out-dir) go before the
    subcommand; the caller passes them."""
    ctx = ctx or default_context()
    env = dict(os.environ, OMP_NUM_THREADS="1", PYTHONDONTWRITEBYTECODE="1")
    if "MPLCONFIGDIR" not in env:
        # matplotlib is imported lazily by the plotting path; keep its cache out of $HOME.
        env["MPLCONFIGDIR"] = tempfile.mkdtemp(prefix="mpl-")
    cmd = [sys.executable, "-u", "caiso_dam_estimator.py", *argv]
    return subprocess.run(
        cmd, cwd=ctx.repo_root, env=env, text=True, capture_output=True, check=check
    )
