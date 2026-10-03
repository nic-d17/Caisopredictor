"""`.gitignore` can neither hide what production commits nor let a derived artifact in.
`publish()` runs `git add forecasts data models daily_loop.sh`: every tracked file there, and
every name production writes (a weather snapshot, a forecast CSV and PNG, a re-issue, the
scorecard, a model bundle), must not be ignored; the warehouse file, derived parquet and dbt
output must be. `.DS_Store` is tracked and ignored on purpose, so the rule is about the
three staged directories, not every tracked file."""

import subprocess

import pytest
from est_harness import REPO_ROOT

STAGED_DIRS = ("data/", "forecasts/", "models/")
PRODUCTION_WRITES = [
    "data/wx_snapshots/wx_20261101T1640Z_2026-11-02.csv",
    "forecasts/dam_TH_SP15_GEN-APND_2026-11-02.csv",
    "forecasts/dam_TH_SP15_GEN-APND_2026-11-02.png",
    "forecasts/dam_TH_SP15_GEN-APND_2026-11-02.reissue-20261101T1700Z.csv",
    "forecasts/dam_TH_SP15_GEN-APND_2026-11-02.reissue-20261101T1700Z.png",
    "forecasts/scorecard.csv",
    "forecasts/reissues.csv",
    "models/dam_TH_SP15_GEN-APND.joblib",
]
MUST_BE_IGNORED = [
    "warehouse/caiso.duckdb",
    "warehouse/caiso.duckdb.wal",
    "lake/derived/x.parquet",
    "warehouse/target/manifest.json",
    "warehouse/dbt_packages/dbt_utils/README.md",
]


def _git(*args: str, stdin: str = "") -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", *args], cwd=REPO_ROOT, input=stdin, capture_output=True, text=True
    )


@pytest.fixture(scope="module")
def tracked() -> list[str]:
    probe = _git("rev-parse", "--is-inside-work-tree")
    if probe.returncode != 0 or probe.stdout.strip() != "true":
        pytest.skip("not a git work tree")
    return _git("ls-files", "-z").stdout.split("\0")


def _ignored(paths: list[str]) -> set[str]:
    run = _git("check-ignore", "--no-index", "--stdin", stdin="\n".join(paths) + "\n")
    return set(run.stdout.split())


def test_nothing_production_stages_is_ignored(tracked):
    staged = [p for p in tracked if p.startswith(STAGED_DIRS)]
    assert len(staged) > 50
    assert _ignored(staged + PRODUCTION_WRITES) == set()


def test_derived_artifacts_are_ignored(tracked):
    assert _ignored(MUST_BE_IGNORED) == set(MUST_BE_IGNORED)


def test_no_derived_artifact_is_tracked(tracked):
    offenders = [
        p
        for p in tracked
        if p.endswith((".duckdb", ".duckdb.wal", ".parquet"))
        or p.startswith(("warehouse/target/", "warehouse/dbt_packages/"))
    ]
    assert offenders == []
