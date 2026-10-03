"""The `ingest` command: status, check and run through the real entry point."""

import subprocess
import sys
from datetime import date

import pytest
from ingest_fakes import FakeOasis, at, no_sleep

from caiso_platform import estimator_api as est
from caiso_platform.ingest import cli, core, registry
from caiso_platform.paths import REPO_ROOT


def run_cli(*args, env=None):
    return subprocess.run(
        [sys.executable, "-m", "caiso_platform", "ingest", *args],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        env=env,
    )


def test_status_prints_one_line_per_registered_source():
    out = run_cli("status")
    assert out.returncode == 0
    lines = out.stdout.strip().splitlines()
    assert len(lines) == 1 + len(registry.SOURCES) == 14
    assert [line.split()[0] for line in lines[1:]] == list(registry.SOURCES)
    assert lines[0].split()[:4] == ["source", "mode", "host", "rows"]


def test_check_without_sources_checks_every_registered_source(monkeypatch, capsys):
    seen = []
    monkeypatch.setattr(core, "check_one", lambda name: seen.append(name) or [])
    assert cli.main(["check"]) == 0
    assert seen == list(registry.SOURCES)
    assert capsys.readouterr().out.count("[check] ") == len(registry.SOURCES)


def test_check_exits_non_zero_on_an_error_and_zero_on_warnings(monkeypatch, capsys):
    monkeypatch.setattr(core, "check_one", lambda name: ["warn: stale: x"])
    assert cli.main(["check", "--sources", "gas"]) == 0
    assert "gas: ok with warnings" in capsys.readouterr().out
    monkeypatch.setattr(core, "check_one", lambda name: ["no rows"])
    assert cli.main(["check", "--sources", "gas", "ghg"]) == 1
    assert capsys.readouterr().out.count("FAILED") == 2


def test_unknown_source_exits_non_zero_with_the_known_names():
    out = run_cli("check", "--sources", "nope")
    assert out.returncode == 2
    assert "unknown source(s) ['nope']" in out.stderr and "fmm_lmp" in out.stderr


def test_external_source_under_run_exits_non_zero_with_the_message():
    out = run_cli("run", "--sources", "lmp_dam")
    assert out.returncode == 2
    assert "lmp_dam is written by the forecast loop" in out.stderr


def test_run_reports_the_result_and_its_problems(tmp_lake_ctx, monkeypatch, capsys):
    fake = FakeOasis(at(date(2026, 1, 20)))
    fake.short_days = {date(2026, 1, 3): 90}
    monkeypatch.setattr(est, "oasis_chunk", fake)
    monkeypatch.setattr(core, "default_context", lambda: tmp_lake_ctx)
    real = core.ingest_one
    monkeypatch.setattr(
        core, "ingest_one", lambda *a, **kw: real(*a, **{**kw, "now": fake.now, "sleep": no_sleep})
    )
    assert cli.main(["run", "--sources", "fmm_lmp", "--start", "2026-01-01", "--no-promote"]) == 0
    out = capsys.readouterr().out
    assert "[ingest] fmm_lmp missing 2026-01-01..2026-01-21: requests=" in out
    assert "warn: short day 2026-01-03 n=90" in out and "(dry run)" in out
    fake.fail_days = {date(2026, 1, 3)}
    fake.short_days = {}
    assert cli.main(["run", "--sources", "fmm_lmp", "--start", "2026-01-01"]) == 1
    assert "FAILED" in capsys.readouterr().out


def test_bad_date_is_rejected():
    out = run_cli("run", "--sources", "fmm_lmp", "--start", "yesterday")
    assert out.returncode == 2 and "invalid _date value" in out.stderr


@pytest.mark.network
def test_one_real_fmm_day_has_96_intervals():
    """One request against OASIS: the newest complete UTC day before yesterday."""
    from datetime import UTC, datetime, timedelta

    from caiso_platform.ingest import fmm

    day = datetime.now(UTC).date() - timedelta(days=2)
    rows = fmm.fetch_window(day, day + timedelta(days=1))
    assert list(rows.columns) == ["ts_utc", "lmp", "mce", "mcc", "mcl", "mghg"]
    assert len(rows) == 96 and fmm.quarantine_of(rows).empty
    assert rows["ts_utc"].iloc[0] == f"{day} 00:00:00+00:00"
