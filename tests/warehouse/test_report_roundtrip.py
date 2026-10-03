"""The report round trip on real data: `report --write` from the committed build into a temp
directory (the tree is untouched), then `report --check` against the committed build and
against the morning-state build. Every published row depends on nothing but closed windows and
committed platform files, so the same results.json holds on both; a row that differs between
the builds is a defect of the metric, caught here before it reaches the merge ref. Also the
catalog check, the no-null and no-NaN rule on the mart, the headline ids and the model's size."""

import json
import shutil

import pandas as pd
import pytest

from caiso_platform import catalog, report
from caiso_platform.paths import REPO_ROOT
from caiso_platform.seeds import read_seed

pytestmark = pytest.mark.warehouse

BOTH_BUILDS = pytest.mark.parametrize("fixture", ["warehouse", "warehouse_steady"])
MODEL_FILE = (
    REPO_ROOT / "warehouse" / "models" / "marts" / "reporting" / "rpt_published_metrics.sql"
)
TRACKED = [
    REPO_ROOT / "docs" / "results.json",
    REPO_ROOT / "docs" / "results.md",
    REPO_ROOT / "README.md",
]


@pytest.fixture(scope="module")
def written(warehouse, tmp_path_factory):
    """`report --write --docs-dir <tmp> --readme <tmp copy of README.md>` on the committed
    build. The copy carries the results markers (appended when the README has none yet) so the
    block is rendered on real rows."""
    tmp = tmp_path_factory.mktemp("report")
    docs, readme = tmp / "docs", tmp / "README.md"
    shutil.copyfile(REPO_ROOT / "README.md", readme)
    if report.RESULTS_START not in readme.read_text():
        readme.write_text(readme.read_text() + f"\n{report.RESULTS_START}\n{report.RESULTS_END}\n")
    before = {p: p.read_bytes() if p.exists() else None for p in TRACKED}
    assert report.write(warehouse.ctx, docs, readme) == 0
    after = {p: p.read_bytes() if p.exists() else None for p in TRACKED}
    assert after == before, "report --write with --docs-dir and --readme must leave the tree alone"
    return docs, readme


def test_write_renders_every_section_and_the_readme_block(written):
    docs, readme = written
    results = json.loads((docs / "results.json").read_text())
    assert set(results) == {"generated", "platform", "windows", "metrics"}
    sections = {m["section"] for m in results["metrics"]}
    assert {"forecast", "supply", "prices"} <= sections
    assert results["generated"]["build_seconds"] > 0
    assert (
        results["generated"]["data_commit"] is None
        or len(results["generated"]["data_commit"]) == 40
    )
    assert [m["metric_id"] for m in results["metrics"]] == sorted(
        m["metric_id"] for m in results["metrics"]
    )
    block = report.render_readme_block(results)
    assert block in readme.read_text()
    assert len(block.splitlines()) <= 30


@BOTH_BUILDS
def test_check_passes_against_both_builds(request, fixture, written):
    """The same results.json holds on the committed build and on the morning-state build."""
    docs, readme = written
    wh = request.getfixturevalue(fixture)
    assert report.check(wh.ctx, docs, readme) == 0


@BOTH_BUILDS
def test_published_metrics_have_no_null_and_no_nan_value(request, fixture):
    wh = request.getfixturevalue(fixture)
    bad = wh.query(
        "select metric_id from marts.rpt_published_metrics"
        " where value is null or isnan(value) or (baseline_label is not null and"
        " (baseline_value is null or isnan(baseline_value)))"
    )
    assert bad["metric_id"].tolist() == []


@BOTH_BUILDS
def test_every_headline_id_is_published_once(request, fixture):
    wh = request.getfixturevalue(fixture)
    seed = read_seed("headline_metrics")
    published = wh.query(
        "select metric_id, display_order from marts.rpt_published_metrics where is_headline"
        " order by display_order"
    )
    assert (
        published["metric_id"].tolist() == seed.sort_values("display_order")["metric_id"].tolist()
    )
    assert published["metric_id"].is_unique


@BOTH_BUILDS
def test_every_row_quotes_a_closed_window_of_the_seed_with_its_days(request, fixture):
    """Forecast, supply and price rows alike: the window is a seed row and the days lie inside
    it. A supply year is published through the seed's full-calendar-year window, never through
    the data alone."""
    wh = request.getfixturevalue(fixture)
    rows = wh.query(
        "select metric_id, section, window_id, n_days, n_days_in_window, first_date, last_date"
        " from marts.rpt_published_metrics"
    )
    assert set(rows["section"]) >= {"forecast", "supply", "prices"} and rows.notna().all().all()
    assert (rows["n_days"] <= rows["n_days_in_window"]).all()
    windows = read_seed("evaluation_windows").set_index("window_id")
    for r in rows.itertuples():
        assert pd.Timestamp(r.first_date) >= pd.Timestamp(windows.loc[r.window_id, "start_date"])
        assert pd.Timestamp(r.last_date) <= pd.Timestamp(windows.loc[r.window_id, "end_date"])
    supply = rows[rows["section"] == "supply"]
    assert set(supply["window_id"]) == {"cy2024", "cy2025"}
    for r in supply.itertuples():
        w = windows.loc[r.window_id]
        assert r.window_id == f"cy{pd.Timestamp(r.first_date).year}"
        calendar_days = (pd.Timestamp(w["end_date"]) - pd.Timestamp(w["start_date"])).days + 1
        assert r.n_days == r.n_days_in_window == calendar_days


def test_catalog_check_passes_on_the_committed_page(warehouse):
    assert catalog.check(warehouse.ctx, REPO_ROOT / "warehouse" / "MODELS.md") == 0


def test_the_published_metrics_model_stays_under_200_lines():
    assert len(MODEL_FILE.read_text().splitlines()) < 200
