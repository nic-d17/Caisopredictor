"""The morning state of the production data, for the second warehouse build of a session."""

import dataclasses
import os
import re
from datetime import date
from pathlib import Path

import pandas as pd


def newest_issue_day(forecasts_dir: Path, node: str) -> date:
    """Target date of the newest issued forecast file (reissue files excluded)."""
    pattern = re.compile(rf"dam_{re.escape(node)}_(\d{{4}}-\d{{2}}-\d{{2}})\.csv$")
    days = [m.group(1) for p in forecasts_dir.iterdir() if (m := pattern.match(p.name))]
    return date.fromisoformat(max(days))


def morning_state(ctx, root: Path):
    """Inputs as they are right after the morning issue for day D (the newest forecast file):
    the DA price cache ends with Pacific day D-1 and D is unscored. Every other file is linked
    unchanged. On a snapshot taken after an evening scoring-only run this removes the rows that
    run appended; on a morning snapshot it changes nothing."""
    from caiso_platform.timeutil import pt_day_hours_utc

    d = newest_issue_day(ctx.forecasts_dir, ctx.node)
    cut = pt_day_hours_utc(d)[0]
    data, forecasts = root / "data", root / "forecasts"
    data.mkdir()
    forecasts.mkdir()
    for src in ctx.data_dir.iterdir():
        if src.name == f"lmp_{ctx.node}.csv":
            lmp = pd.read_csv(src, dtype=str)
            keep = pd.to_datetime(lmp["ts_utc"], utc=True) < cut
            lmp[keep].to_csv(data / src.name, index=False)
        else:
            os.symlink(src, data / src.name)
    for src in ctx.forecasts_dir.iterdir():
        if src.name in ("scorecard.csv", "reissues.csv"):
            scored = pd.read_csv(src, dtype=str)
            scored[scored["date"] < d.isoformat()].to_csv(forecasts / src.name, index=False)
        else:
            os.symlink(src, forecasts / src.name)
    return dataclasses.replace(ctx, data_dir=data, forecasts_dir=forecasts)
