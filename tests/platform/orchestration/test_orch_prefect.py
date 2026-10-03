"""The Prefect platform flows against the session's ephemeral API: task order, the failure
policy, the backfill windows, one run through the real ingest core, the summary files."""

import dataclasses
import json
import time
from datetime import date, timedelta

import pytest
from orch_fakes import CountingFetch, Fakes, complete_days_ago

from caiso_platform import build
from caiso_platform.ingest import core, fmm, registry
from caiso_platform.orchestration import prefect_flows, summary

pytestmark = pytest.mark.usefixtures("prefect_harness")

PLATFORM = list(registry.PLATFORM_SOURCES)
ALL = list(registry.SOURCES)


@pytest.fixture
def fakes(monkeypatch, tmp_ctx):
    """The core and the build replaced by recorders; retry delays zeroed; outputs under tmp."""
    f = Fakes()
    monkeypatch.setattr(core, "ingest_one", f.ingest_one)
    monkeypatch.setattr(core, "check_one", f.check_one)
    monkeypatch.setattr(build, "run_facts", f.run_facts)
    monkeypatch.setattr(build, "dbt_build", f.dbt_build)
    monkeypatch.setattr(build, "run_dbt", f.run_dbt)
    monkeypatch.setattr(prefect_flows.ingest_source, "retry_delay_seconds", 0)
    monkeypatch.setattr(prefect_flows, "default_context", lambda: tmp_ctx)
    return f


def refresh(**kw):
    return prefect_flows.platform_refresh(return_state=True, **kw)


def backfill(**kw):
    return prefect_flows.platform_backfill(return_state=True, **kw)


def build_steps(fakes):
    return [step for step in fakes.order if step in ("facts", "dbt") or step.startswith("dbt:")]


def test_refresh_happy_path_runs_ingest_then_checks_then_build_and_writes_the_exports(
    fakes, tmp_ctx
):
    state = refresh()
    assert state.is_completed(), state.message
    assert [row[0] for row in fakes.ingested] == PLATFORM
    assert [row[3] for row in fakes.ingested] == ["refetch", "refetch", "refetch", "missing"]
    assert fakes.checked == ALL
    assert fakes.order[: len(PLATFORM)] == [f"ingest:{n}" for n in PLATFORM]
    assert fakes.order[len(PLATFORM) : len(PLATFORM) + len(ALL)] == [f"check:{n}" for n in ALL]
    assert build_steps(fakes) == ["facts", "dbt", "dbt:source freshness"]
    assert fakes.dbt_docs == [False]
    result = state.result()
    assert [r["source"] for r in result["ingest"]] == PLATFORM
    assert [r["source"] for r in result["checks"]] == ALL
    assert "ok" in state.message or "build ok" in state.message
    exports = summary.exports_dir(tmp_ctx)
    body = json.loads((exports / "ingest_summary.json").read_text())
    assert [s["source"] for s in body["sources"]] == ALL
    assert body["sources"][0]["requests"] == 1 and body["sources"][0]["ok"] is True
    assert body["sources"][-1] == {
        "source": "weather_histfcst",
        "mode": "external",
        "required": False,
        "problems": [],
        "ok": True,
    }
    text = (exports / "pnl_summary.md").read_text()
    assert text.startswith("# Platform refresh") and "warehouse not built" in text


def test_refresh_passes_end_lookback_and_docs_through(fakes):
    state = refresh(end=date(2026, 9, 10), lookback_days=3, sources=["fmm_lmp"], docs=True)
    assert state.is_completed()
    assert fakes.ingested == [("fmm_lmp", None, date(2026, 9, 10), "refetch", 3)]
    assert fakes.dbt_docs == [True]


def test_a_required_source_that_is_not_ok_fails_the_flow_and_skips_dbt(fakes):
    fakes.not_ok = {"fmm_lmp"}
    state = refresh()
    assert state.is_failed()
    assert "fmm_lmp" in state.message and "required" in state.message
    assert build_steps(fakes) == []
    # The retry happened (zero delay) and the checks still ran: the summary is complete.
    assert fakes.order.count("ingest:fmm_lmp") == 2
    assert fakes.checked == ALL
    result = state.result(raise_on_failure=False)
    row = next(r for r in result["ingest"] if r["source"] == "fmm_lmp")
    assert row["ok"] is False and "boom" in row["problems"][0]


@pytest.mark.parametrize("flow", ["refresh", "backfill"])
def test_the_ingest_timeout_interrupts_a_hung_call_on_both_attempts(fakes, monkeypatch, flow):
    """The ingest timeout is only a bound if it interrupts the blocking call: Prefect raises in
    the call from a SIGALRM handler, which it installs for a direct call on the main thread
    only when no handler is there yet. A `timeout_seconds` on the flow would install one first
    and demote every task timeout inside to a watcher thread that cannot interrupt a request
    or a sleep (the body would run to its end, be marked TimedOut and be retried whole)."""
    body = 5.0
    attempts: list[float] = []  # how long each call ran before it was interrupted (or returned)

    def hung_ingest(name, start=None, end=None, **kw):
        t0 = time.monotonic()
        try:
            time.sleep(body)
        finally:
            attempts.append(time.monotonic() - t0)
        return fakes.ingest_one(name, start, end, **kw)

    monkeypatch.setattr(core, "ingest_one", hung_ingest)
    monkeypatch.setattr(prefect_flows.ingest_source, "timeout_seconds", 1)
    t0 = time.monotonic()
    if flow == "refresh":
        state = refresh(sources=["fmm_lmp"], build=False)
    else:
        state = backfill(start=date(2026, 1, 1), end=date(2026, 1, 10), sources=["fmm_lmp"])
    wall = time.monotonic() - t0
    assert state.is_failed() and "fmm_lmp" in state.message
    assert len(attempts) == 2  # one retry
    assert max(attempts) < body / 2, f"{attempts}: a call ran past its timeout"
    assert wall < 2 * body, f"{wall:.1f} s: the timeout did not interrupt the call"
    row = state.result(raise_on_failure=False)["ingest"][0]
    assert row["ok"] is False and row["problems"][0].startswith("TimedOut")


def test_an_optional_source_failing_completes_with_a_message_and_dbt_runs(fakes):
    fakes.not_ok = {"resource_wx_wind"}
    state = refresh()
    assert state.is_completed()
    assert "resource_wx_wind" in state.message and "optional" in state.message
    assert "dbt" in fakes.order


def test_soft_ingest_downgrades_a_required_failure_and_dbt_runs(fakes):
    fakes.not_ok = {"fmm_lmp"}
    state = refresh(soft_ingest=True)
    assert state.is_completed()
    assert "fmm_lmp" in state.message
    assert build_steps(fakes) == ["facts", "dbt", "dbt:source freshness"]


def test_an_external_check_problem_completes_with_a_message_and_dbt_runs(fakes, tmp_ctx):
    fakes.check_problems = {"gas": ["3 missing hourly stamp(s) in the trailing 45 days"]}
    state = refresh()
    assert state.is_completed()
    assert "gas" in state.message and "external" in state.message
    assert "dbt" in fakes.order
    body = json.loads((summary.exports_dir(tmp_ctx) / "ingest_summary.json").read_text())
    gas = next(s for s in body["sources"] if s["source"] == "gas")
    assert gas["ok"] is False and gas["problems"] == fakes.check_problems["gas"]
    assert "check gas: 3 missing" in (summary.exports_dir(tmp_ctx) / "pnl_summary.md").read_text()


def test_a_platform_check_warning_is_in_the_summary_but_not_the_message(fakes, tmp_ctx):
    fakes.check_problems = {"fmm_lmp": ["warn: stale: last stamp is 40 h old (bar 36 h)"]}
    state = refresh()
    assert state.is_completed() and state.name == "Completed"
    body = json.loads((summary.exports_dir(tmp_ctx) / "ingest_summary.json").read_text())
    assert body["sources"][0]["check_problems"] == fakes.check_problems["fmm_lmp"]


def test_a_platform_check_error_follows_the_required_policy(fakes):
    fakes.check_problems = {"fmm_lmp": ["day 2026-09-01 has 95 intervals, expected 96"]}
    assert refresh().is_failed()
    fakes.check_problems = {"resource_wx_sites": ["no rows"]}
    state = refresh()
    assert state.is_completed() and "resource_wx_sites" in state.message


def _run_results(path, *nodes):
    path.parent.mkdir(parents=True, exist_ok=True)
    results = [
        {"unique_id": uid, "status": status, "failures": failures, "execution_time": 0.12345}
        for uid, status, failures in nodes
    ]
    path.write_text(json.dumps({"results": results}))


def test_dbt_failure_fails_the_flow_naming_the_failed_nodes(fakes, tmp_ctx, tmp_path, monkeypatch):
    ctx = dataclasses.replace(tmp_ctx, warehouse_dir=tmp_path / "warehouse")
    monkeypatch.setattr(prefect_flows, "default_context", lambda: ctx)
    _run_results(
        ctx.warehouse_dir / "target" / "run_results.json",
        ("model.caiso_warehouse.dim_hour", "success", None),
        ("test.caiso_warehouse.not_null_x", "fail", 3),
    )
    fakes.dbt_rc = 1
    state = refresh()
    assert state.is_failed()
    assert "dbt build exit 1" in state.message and "not_null_x" in state.message
    assert fakes.freshness_calls == 0


def test_run_results_rows_read_the_copy_after_success_and_dbt_file_after_failure(tmp_ctx, tmp_path):
    ctx = dataclasses.replace(tmp_ctx, warehouse_dir=tmp_path / "warehouse")
    _run_results(ctx.warehouse_dir / "target" / "run_results.json", ("model.x", "error", None))
    assert prefect_flows._run_results_rows(ctx, 1) == [
        {"unique_id": "model.x", "status": "error", "failures": None, "execution_time": 0.123}
    ]
    assert prefect_flows._run_results_rows(ctx, 0) == []  # no copy of a successful build yet
    _run_results(ctx.derived_dir / "run_results_build.json", ("model.y", "success", 0))
    assert [r["unique_id"] for r in prefect_flows._run_results_rows(ctx, 0)] == ["model.y"]


def test_unknown_or_external_source_name_raises_before_any_task(fakes):
    with pytest.raises(ValueError, match="not a platform source"):
        prefect_flows.platform_refresh(sources=["nope"])
    with pytest.raises(ValueError, match="external caches are checked"):
        prefect_flows.platform_refresh(sources=["fmm_lmp", "lmp_dam"])
    assert fakes.order == []


def test_no_ingest_runs_no_ingest_task_and_no_build_runs_no_build_task(fakes):
    state = refresh(ingest=False)
    assert state.is_completed() and fakes.ingested == [] and fakes.checked == ALL
    assert build_steps(fakes) == ["facts", "dbt", "dbt:source freshness"]
    fakes.order.clear()
    state = refresh(build=False)
    assert state.is_completed() and build_steps(fakes) == []
    assert [row[0] for row in fakes.ingested] == PLATFORM


def test_backfill_runs_one_ingest_task_per_chunk_window(fakes):
    start, end = date(2026, 1, 1), date(2026, 3, 2)  # 60 days on a 25-day source
    state = backfill(start=start, end=end, sources=["fmm_lmp"], mode="refetch")
    assert state.is_completed(), state.message
    windows = core.chunk_windows(start, end, 25)
    assert len(windows) == 3
    assert fakes.ingested == [("fmm_lmp", a, b, "refetch", None) for a, b in windows]
    assert build_steps(fakes) == []
    assert "3 window(s)" in state.message


def test_backfill_with_build_appends_the_build_tasks(fakes):
    state = backfill(start=date(2026, 1, 1), end=date(2026, 1, 10), sources=["fmm_lmp"], build=True)
    assert state.is_completed()
    assert build_steps(fakes) == ["facts", "dbt", "dbt:source freshness"]


def test_backfill_stops_a_source_at_its_first_failed_window_and_fails(fakes):
    fakes.not_ok = {"fmm_lmp"}
    state = backfill(start=date(2026, 1, 1), end=date(2026, 3, 2), sources=["fmm_lmp"])
    assert state.is_failed() and "fmm_lmp" in state.message
    assert fakes.order == ["ingest:fmm_lmp", "ingest:fmm_lmp"]  # one window, one retry


def test_backfill_refuses_an_external_or_snapshot_source_before_any_task(fakes):
    for bad in (["lmp_dam"], ["resource_wx_sites"], ["fmm_lmp", "nope"], []):
        with pytest.raises(ValueError):
            prefect_flows.platform_backfill(date(2026, 1, 1), date(2026, 1, 2), bad)
    with pytest.raises(ValueError, match="mode"):
        prefect_flows.platform_backfill(date(2026, 1, 1), date(2026, 1, 2), ["fmm_lmp"], "all")
    assert fakes.order == []


def test_backfill_through_the_real_core_writes_the_year_file_and_a_rerun_makes_no_request(
    monkeypatch, tmp_lake_ctx
):
    fetch = CountingFetch()
    monkeypatch.setattr(fmm, "fetch_window", fetch)
    monkeypatch.setattr(prefect_flows, "default_context", lambda: tmp_lake_ctx)
    monkeypatch.setattr(prefect_flows.ingest_source, "retry_delay_seconds", 0)
    start, end = complete_days_ago(2, 3)

    state = backfill(start=start, end=end, sources=["fmm_lmp"])
    assert state.is_completed(), state.message
    assert fetch.calls == [(start, end)]
    node_dir = tmp_lake_ctx.lake_raw_dir / "fmm_lmp" / tmp_lake_ctx.node
    years = sorted({start.year, (end - timedelta(days=1)).year})
    assert [p.name for p in fmm.year_files(node_dir)] == [f"{y}.csv" for y in years]
    assert len(fmm.read_rows(node_dir)) == 3 * 96
    row = state.result()["ingest"][0]
    assert row["ok"] and row["requests"] == 1 and row["rows_added"] == 288

    again = backfill(start=start, end=end, sources=["fmm_lmp"])
    assert again.is_completed(), again.message
    assert fetch.calls == [(start, end)]
    row = again.result()["ingest"][0]
    assert row["ok"] and row["requests"] == 0 and row["rows_added"] == 0
    assert row["rows_before"] == row["rows_after"] == 288
