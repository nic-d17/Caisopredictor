"""What the issue path may import. Nothing on it reaches the analytics platform or its
heavy dependencies (the platform cannot break an issue-path import if the issue path cannot
reach it), `import caiso_dam_estimator` stays lean (the models and matplotlib load lazily,
so `evaluate` starts fast), and the two legacy analytics scripts still find the ten facade
names they import."""

import ast
import subprocess
import sys

import pytest
from est_harness import REPO_ROOT

ALLOWED_THIRD_PARTY = {
    "pandas",
    "numpy",
    "requests",
    "joblib",
    "sklearn",
    "matplotlib",
    "holidays",
    "scipy",
    "openpyxl",
}
FORBIDDEN = {"caiso_platform", "duckdb", "dbt", "pyarrow", "flytekit"}
HEAVY = ["sklearn", "scipy", "matplotlib", "holidays", "duckdb", "prefect", "caiso_platform"]
FACADE_NAMES = [
    "LA_TZ",
    "load_cache",
    "apply_walk_forward",
    "build_features",
    "build_fuel_features",
    "build_iso_features",
    "build_lag_features",
    "build_outage_features",
    "estimate_for_frame",
    "select_issue_vintage",
]


def _issue_path_files():
    files = [
        REPO_ROOT / n
        for n in ("caiso_dam_estimator.py", "daily_loop.py", "flows.py", "battery_sim.py")
    ]
    package = REPO_ROOT / "caiso_dam"
    if package.is_dir():
        files += sorted(package.rglob("*.py"))
    return files


def _imports(path):
    for node in ast.walk(ast.parse(path.read_text())):
        if isinstance(node, ast.Import):
            for alias in node.names:
                yield alias.name.split(".")[0]
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            yield node.module.split(".")[0]


@pytest.mark.parametrize("path", _issue_path_files(), ids=lambda p: str(p.relative_to(REPO_ROOT)))
def test_issue_path_imports_stay_inside_requirements(path):
    local = {"caiso_dam_estimator", "caiso_dam", "daily_loop", "battery_sim", "__future__"}
    third_party = {m for m in _imports(path) if m not in sys.stdlib_module_names and m not in local}
    allowed = ALLOWED_THIRD_PARTY | ({"prefect"} if path.name == "flows.py" else set())
    assert third_party <= allowed, f"{path.name} imports {sorted(third_party - allowed)}"
    assert not third_party & FORBIDDEN


def test_importing_the_forecaster_is_lean():
    code = (
        f"import sys, caiso_dam_estimator\nprint(sorted(m for m in {HEAVY!r} if m in sys.modules))"
    )
    run = subprocess.run(
        [sys.executable, "-c", code], cwd=REPO_ROOT, capture_output=True, text=True
    )
    assert run.returncode == 0, run.stderr
    assert run.stdout.strip() == "[]", f"import caiso_dam_estimator loaded {run.stdout.strip()}"


def test_facade_exports_the_names_the_legacy_scripts_import():
    code = "import caiso_dam_estimator as est\n" + "".join(
        f"assert callable(est.{n}) or isinstance(est.{n}, str), {n!r}\n" for n in FACADE_NAMES
    )
    run = subprocess.run(
        [sys.executable, "-c", code], cwd=REPO_ROOT, capture_output=True, text=True
    )
    assert run.returncode == 0, run.stderr


def test_battery_sim_selftest_passes():
    run = subprocess.run(
        [sys.executable, "battery_sim.py", "selftest"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
    )
    assert run.returncode == 0, run.stdout + run.stderr
    assert "[selftest] LP OK" in run.stdout
