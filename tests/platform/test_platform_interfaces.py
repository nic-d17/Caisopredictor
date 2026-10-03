"""The shared interfaces of the platform: the derived-file registry, the time helpers, the
file writers, the forecaster seam, the command wiring, and the repository conventions that keep
the forecast loop safe (nothing generated under its directories, no file name that Prefect or
Python would read by accident, test modules named so two directories can never collide)."""

import ast
import json
import re
import subprocess
import sys
from datetime import date
from pathlib import Path

import pandas as pd
import pyarrow.parquet as pq
import pytest
import yaml

from caiso_platform import __main__ as cli
from caiso_platform import build, estimator_api, schemas, timeutil
from caiso_platform.io import update_manifest, upsert_csv, write_manifest, write_parquet
from caiso_platform.paths import REPO_ROOT, default_context


@pytest.mark.parametrize("table", sorted(schemas.DERIVED))
def test_empty_typed_parquet_round_trips(table, tmp_ctx):
    result = write_parquet(table, None, tmp_ctx)
    assert result.rows == 0
    assert pq.read_schema(result.path).equals(schemas.arrow_schema(table))


def test_write_parquet_refuses_a_frame_that_does_not_match_the_registry(tmp_ctx):
    with pytest.raises(ValueError, match="do not match registry"):
        write_parquet("resource_generation", pd.DataFrame({"resource_id": ["x"]}), tmp_ctx)


@pytest.mark.parametrize("name", sorted(schemas.RAW))
def test_raw_file_registry_is_self_consistent(name):
    spec = schemas.RAW[name]
    assert set(spec.key) <= set(spec.columns)
    assert spec.time_column is None or spec.time_column in spec.columns
    assert len(spec.columns) == len(set(spec.columns))
    path = schemas.raw_path(name, default_context().lake_raw_dir, default_context().node)
    assert "{" not in str(path)


def test_rt_finality_constant_matches_the_dbt_var():
    project = yaml.safe_load((REPO_ROOT / "warehouse" / "dbt_project.yml").read_text())
    assert project["vars"]["rt_final_after_days"] == schemas.RT_FINAL_AFTER_DAYS


@pytest.mark.parametrize(
    ("day", "n_hours"),
    [
        (date(2025, 11, 2), 25),
        (date(2026, 3, 8), 23),
        (date(2026, 7, 8), 24),
        (date(2026, 11, 1), 25),
    ],
)
def test_pacific_day_has_23_24_or_25_hours(day, n_hours):
    hours = timeutil.pt_day_hours_utc(day)
    assert len(hours) == n_hours
    assert str(hours.tz) == "UTC"
    assert hours.is_unique and hours.is_monotonic_increasing


def test_bid_deadline_is_ten_pacific_on_the_day_before():
    assert timeutil.bid_deadline_utc(date(2026, 7, 8)) == pd.Timestamp("2026-07-07 17:00", tz="UTC")
    assert timeutil.bid_deadline_utc(date(2025, 11, 3)) == pd.Timestamp(
        "2025-11-02 18:00", tz="UTC"
    )


def test_stamp_day_rows_by_position_on_the_25_hour_day():
    he = [1, 2, 2, *range(3, 25)]
    seq, ts = timeutil.stamp_day_rows(date(2025, 11, 2), he)
    assert seq == list(range(1, 26))
    assert ts[1] == pd.Timestamp("2025-11-02 08:00", tz="UTC")
    assert ts[2] == pd.Timestamp("2025-11-02 09:00", tz="UTC")


def test_stamp_day_rows_partial_day_maps_through_he_pt():
    seq, ts = timeutil.stamp_day_rows(date(2026, 8, 25), list(range(1, 18)))
    assert seq == list(range(1, 18))
    assert ts[0] == pd.Timestamp("2026-08-25 07:00", tz="UTC")
    # Spring-forward day with one hour dropped: HE 3 does not exist, HE 4 is the third hour.
    seq, _ = timeutil.stamp_day_rows(date(2026, 3, 8), [1, 2, 4, 5])
    assert seq == [1, 2, 3, 4]


def test_stamp_day_rows_partial_25_hour_day_is_unresolved():
    seq, ts = timeutil.stamp_day_rows(date(2025, 11, 2), [1, 2, 3])
    assert seq == [None, None, None] and ts == [None, None, None]


def test_complete_pt_days():
    idx = pd.date_range("2026-03-07 08:00", "2026-03-10 05:00", freq="h", tz="UTC")
    assert timeutil.complete_pt_days(idx) == [date(2026, 3, 7), date(2026, 3, 8)]


def test_upsert_csv_is_idempotent_and_counts_changes(tmp_path):
    path = tmp_path / "x.csv"
    first = pd.DataFrame(
        {
            "ts_utc": ["2026-01-01 00:00:00+00:00", "2026-01-01 00:15:00+00:00"],
            "lmp": [1.5, 2.5],
            "fetched_at_utc": ["a", "a"],
        }
    )
    stats = upsert_csv(path, first, ["ts_utc"], compare=["lmp"])
    assert (stats.rows_before, stats.rows_after, stats.rows_added, stats.rows_changed) == (
        0,
        2,
        2,
        0,
    )
    before = path.read_bytes()
    again = upsert_csv(path, first, ["ts_utc"], compare=["lmp"])
    assert (again.rows_added, again.rows_changed) == (0, 0)
    assert path.read_bytes() == before
    revised = pd.DataFrame(
        {
            "ts_utc": ["2026-01-01 00:15:00+00:00", "2026-01-01 00:30:00+00:00"],
            "lmp": [9.0, 3.5],
            "fetched_at_utc": ["b", "b"],
        }
    )
    stats = upsert_csv(path, revised, ["ts_utc"], compare=["lmp"])
    assert (stats.rows_after, stats.rows_added, stats.rows_changed) == (3, 1, 1)
    assert list(pd.read_csv(path)["lmp"]) == [1.5, 9.0, 3.5]


def test_build_manifest_accumulates_step_seconds(tmp_ctx):
    write_manifest([], tmp_ctx, step_seconds={"facts.replay": 1.5})
    update_manifest(tmp_ctx, step_seconds={"dbt_build": 2.0})
    body = json.loads((tmp_ctx.derived_dir / "_manifest.json").read_text())
    assert body["step_seconds"] == {"facts.replay": 1.5, "dbt_build": 2.0}
    assert body["build_seconds"] == 3.5


def test_estimator_seam_exports_the_frozen_names():
    names = """LA_TZ DEFAULT_NODE LOAD_CITIES WIND_SITES SOLAR_SITES OASIS_CHUNK_DAYS
        OASIS_SLEEP_SECONDS ARCHIVE_LAG_DAYS HISTFCST_LAG_DAYS PREVRUN_START SESSION load_cache
        build_issue_lag_features select_issue_vintage oasis_chunk fetch_dam_lmp fetch_gas_prices
        fetch_ghg_prices fetch_load_forecast fetch_ren_forecast fetch_outages fetch_weather_history
        fetch_weather_histfcst fetch_weather_prevrun run_cli""".split()
    assert [n for n in names if not hasattr(estimator_api, n)] == []


def _imported_modules(path):
    tree = ast.parse(path.read_text())
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            yield from (alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            yield node.module


def test_only_the_seams_import_the_forecaster_and_the_battery_sim():
    allowed = {"caiso_dam_estimator": "estimator_api.py", "battery_sim": "battery_api.py"}
    offenders = []
    for path in sorted((REPO_ROOT / "caiso_platform").rglob("*.py")):
        for module in _imported_modules(path):
            top = module.split(".")[0]
            if top == "caiso_dam" or (top in allowed and path.name != allowed[top]):
                offenders.append(f"{path.relative_to(REPO_ROOT)} imports {module}")
    assert offenders == []


def test_no_root_file_that_prefect_or_pip_would_read():
    # Prefect loads settings from pyproject.toml, prefect.toml and .env in its working directory,
    # which is the clone root on the managed runner; a malformed one fails every run at import.
    for name in ("pyproject.toml", "setup.py", "setup.cfg", "prefect.toml", ".env"):
        assert not (REPO_ROOT / name).exists(), f"{name} must not exist at the repo root"


def test_no_root_entry_shadows_a_standard_library_module():
    # The repo root is sys.path[0] for every production process; `python caiso_dam_estimator.py`
    # would import a root calendar.py or queue.py instead of the standard library's.
    stems = {
        p.stem if p.is_file() else p.name for p in REPO_ROOT.iterdir() if not p.name.startswith(".")
    }
    clashes = sorted(stems & set(sys.stdlib_module_names))
    assert clashes == [], f"root entries shadowing the standard library: {clashes}"
    assert not (REPO_ROOT / "sitecustomize.py").exists()
    assert not (REPO_ROOT / "usercustomize.py").exists()
    # Inside the packages the same rule holds, except `io`, which is imported at interpreter
    # start and therefore cannot be shadowed by a later sys.path entry.
    offenders = []
    for package in ("caiso_platform", "caiso_dam"):
        for path in (REPO_ROOT / package).rglob("*.py"):
            if path.stem in sys.stdlib_module_names and path.stem not in {"io"}:
                offenders.append(str(path.relative_to(REPO_ROOT)))
    assert offenders == []


# Test modules are collected without packages (no __init__.py), so two files with one basename in
# different directories cannot be imported in the same session. Every file under tests/ therefore
# carries the prefix of its directory, which also keeps the areas apart at a glance.
TEST_PREFIXES = {
    "tests/platform": ("platform",),
    "tests/platform/ingest": ("ingest",),
    "tests/platform/sim": ("sim",),
    "tests/platform/facts": ("facts",),
    "tests/platform/orchestration": ("orch",),
    "tests/estimator": ("est",),
    "tests/prod_contract": ("prod",),
    "tests/refactor_proof": ("proof",),
    "tests/warehouse": ("core", "forecast", "prices", "supply", "pnl", "report"),
}


def test_test_modules_carry_the_prefix_of_their_directory():
    offenders = []
    for path in sorted((REPO_ROOT / "tests").rglob("*.py")):
        rel = path.relative_to(REPO_ROOT)
        if path.name == "conftest.py" or {"reference", "fixtures"} & set(rel.parts):
            continue
        prefixes = TEST_PREFIXES.get(str(rel.parent))
        if prefixes is None:
            offenders.append(f"{rel}: directory not in TEST_PREFIXES")
            continue
        if not any(path.name.startswith((f"test_{p}_", f"{p}_")) for p in prefixes):
            offenders.append(f"{rel}: expected prefix test_<{'|'.join(prefixes)}>_ or <prefix>_")
    assert offenders == []


def test_dbt_singular_tests_and_doc_blocks_carry_their_folder_prefix():
    # dbt test names and doc block names are global: a folder prefix keeps parallel work apart.
    offenders = []
    for path in sorted((REPO_ROOT / "warehouse" / "tests").rglob("*.sql")):
        area = path.parent.name
        if area != "generic" and not path.name.startswith(f"{area}__"):
            offenders.append(f"{path.relative_to(REPO_ROOT)}: expected prefix {area}__")
    for path in sorted((REPO_ROOT / "warehouse" / "models").rglob("*.md")):
        if path.name == "docs.md" and path.parent.name == "models":
            continue
        for block in re.findall(r"{%\s*docs\s+(\w+)\s*%}", path.read_text()):
            if not block.startswith(f"{path.parent.name}__"):
                offenders.append(f"{path.relative_to(REPO_ROOT)}: doc block {block}")
    assert offenders == []


# Committed text is written as the author of the repository, in the present tense, about what the
# code does. Vocabulary of how the repository was assembled, and paths that exist only on the
# machine it was assembled on, are refused here so that a slip fails in the tree that made it.
# The phrases are assembled at run time so that this file is not its own first offender.
VOICE_SUFFIXES = {".md", ".py", ".sql", ".yml", ".yaml", ".ini", ".toml", ".sh", ".txt"}
VOICE_EXEMPT_PREFIXES = (
    "data/",
    "forecasts/",
    "models/",
    "dashboard/",
    "docs/archive/",
    "lake/raw/",
    "tests/refactor_proof/reference/",
    "caiso_dam/",  # moved verbatim from the script below, which predates these rules
    "caiso_dam_estimator.py",
    "battery_sim.py",
    "exp_bundle_value.py",
    "daily_loop.py",
    "daily_loop.sh",
    "flows.py",
    "prefect.yaml",
    ".github/workflows/daily.yml",
)


def _voice_patterns():
    words = [
        "build" + " team",
        "the " + "owner",
        "unverified" + " until",
        "work" + "stream",
        "integ" + "rator",
        "the " + "lead",
        "crit" + "ique",
        "design" + r"\.md",
        "team_" + "rules",
        "ag" + "ents",
        "wave" + r" [0-9]",
    ]
    paths = ["/Users" + "/", ".claude" + "/", "scratch" + "/"]
    return [re.compile(rf"\b{w}\b", re.IGNORECASE) for w in words] + [
        re.compile(re.escape(p)) for p in paths
    ]


def _tracked_text_files():
    # Tracked files plus untracked ones git would not ignore: a leak fails before it is committed.
    out = subprocess.run(
        ["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    for rel in filter(None, out.split("\0")):
        if rel.startswith(VOICE_EXEMPT_PREFIXES) or not (REPO_ROOT / rel).is_file():
            continue
        name = rel.rsplit("/", 1)[-1]
        if name == "Makefile" or Path(name).suffix in VOICE_SUFFIXES:
            yield rel
        elif rel.startswith("warehouse/seeds/") and name.endswith(".csv"):
            yield rel  # seed descriptions are prose too


def test_committed_text_keeps_the_repository_voice():
    patterns = _voice_patterns()
    offenders = []
    for rel in _tracked_text_files():
        lines = (REPO_ROOT / rel).read_text(errors="replace").splitlines()
        for lineno, line in enumerate(lines, 1):
            for pattern in patterns:
                if pattern.search(line):
                    offenders.append(f"{rel}:{lineno}: {pattern.pattern}")
    assert offenders == []


def test_fact_steps_resolve_and_every_command_is_wired():
    assert [name for name, _ in build.FACT_STEPS] == [
        "replay",
        "forecasts",
        "bids",
        "dispatch",
        "generation",
    ]
    for dotted in list(dict(build.FACT_STEPS).values()) + list(cli.COMMANDS.values()):
        module, _, attr = dotted.partition(":")
        assert callable(getattr(__import__(module, fromlist=[attr]), attr))


def _run_cli(*args):
    return subprocess.run(
        [sys.executable, "-m", "caiso_platform", *args],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
    )


def test_cli_help_and_unknown_command():
    assert _run_cli("--help").returncode == 0
    assert _run_cli("nope").returncode == 2


def test_platform_outputs_live_outside_the_directories_the_production_loop_stages():
    ctx = default_context()
    staged = {REPO_ROOT / d for d in ("data", "forecasts", "models")}
    for path in (ctx.derived_dir, ctx.lake_raw_dir, ctx.duckdb_path):
        path = Path(path).resolve()
        assert not any(path == d or d in path.parents for d in staged), path
