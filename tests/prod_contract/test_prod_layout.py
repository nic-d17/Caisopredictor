"""Files the production runners read by name, and names they must not meet.

`pip install -r requirements.txt` is the only install step of both runners, so that file
stays light and free of local paths. Prefect reads settings from a `pyproject.toml`,
`prefect.toml` or `.env` in its working directory, which is the clone root, so none may
exist. The repo root is `sys.path[0]` for every production process, so no root entry may
shadow a standard-library module, no root `sitecustomize.py` may run on import, and no
directory may take the name of a package the issue path or dbt resolves. Only `daily.yml`
may push, under the `daily-loop` concurrency group."""

import re
import sys

import pytest
from est_harness import REPO_ROOT

FORBIDDEN_REQUIREMENTS = re.compile(
    r"^\s*(-e\b|\.{1,2}/|/|duckdb|dbt|pyarrow|prefect|flytekit|pytest|ruff)", re.IGNORECASE
)
FORBIDDEN_ROOT_FILES = [
    "pyproject.toml",
    "setup.py",
    "setup.cfg",
    "prefect.toml",
    ".env",
    "sitecustomize.py",
    "usercustomize.py",
]
FORBIDDEN_ROOT_DIRS = ["dbt", "platform", "prefect", "config", "flows", "caiso_dam_estimator"]


def test_requirements_stay_light_and_local_path_free():
    lines = [ln.strip() for ln in (REPO_ROOT / "requirements.txt").read_text().splitlines()]
    offenders = [
        ln for ln in lines if ln and not ln.startswith("#") and FORBIDDEN_REQUIREMENTS.match(ln)
    ]
    assert offenders == []


@pytest.mark.parametrize("name", FORBIDDEN_ROOT_FILES)
def test_no_root_file_a_runner_would_read(name):
    assert not (REPO_ROOT / name).exists(), name


@pytest.mark.parametrize("name", FORBIDDEN_ROOT_DIRS)
def test_no_root_directory_that_shadows_a_package(name):
    assert not (REPO_ROOT / name).is_dir(), name


def test_no_root_entry_shadows_a_standard_library_module():
    stems = {
        p.stem if p.is_file() else p.name for p in REPO_ROOT.iterdir() if not p.name.startswith(".")
    }
    assert sorted(stems & set(sys.stdlib_module_names)) == []


def test_no_requirements_file_below_the_root():
    # actions/setup-python keys its pip cache on every **/requirements.txt.
    nested = [
        p
        for p in REPO_ROOT.rglob("requirements.txt")
        if p.parent != REPO_ROOT
        and not any(part.startswith(".") for part in p.relative_to(REPO_ROOT).parts)
    ]
    assert nested == []


def test_only_the_daily_workflow_can_write_and_use_its_concurrency_group():
    for path in sorted((REPO_ROOT / ".github" / "workflows").glob("*.yml")):
        if path.name == "daily.yml":
            continue
        text = path.read_text()
        assert "contents: write" not in text, path.name
        assert not re.search(r"group:\s*daily-loop\b", text), path.name
