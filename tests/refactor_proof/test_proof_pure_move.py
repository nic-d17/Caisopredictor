"""The pure-move verifier: OK on the repository's own forecaster, OK on a faithful split of
the miniature monolith, and FAIL on each way a split can go wrong (a definition duplicated,
a statement added, a body edited, a `__file__`, a name the shim no longer exports, a module
that binds a global to the wrong object, an import that shadows a builtin or rebinds a moved
name, a second assignment to a constant, a subpackage with import-time code, a module
imported for a side effect that rebinds an exported object). The package-mode rules run here
on the synthetic package, so they are exercised before the real package exists."""

import subprocess
import sys
from pathlib import Path

import proof_fixture
import proof_verify
import pytest
from est_harness import CANDIDATE, REFERENCE, REPO_ROOT

VERIFY = Path(proof_verify.__file__)


def _run(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(VERIFY), *args], capture_output=True, text=True, cwd=REPO_ROOT
    )


def test_repository_candidate_is_a_pure_move_of_the_reference():
    args = ["--reference", str(REFERENCE), "--shim", str(CANDIDATE)]
    package = REPO_ROOT / "caiso_dam"
    if package.is_dir():
        args += ["--package", str(package)]
    run = _run(*args)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.startswith("OK: 55 functions, 35 constants, 1 statement, "), run.stdout


def test_self_test_gives_ok_then_a_fail_per_mutation():
    run = _run("--self-test")
    assert run.returncode == 0, run.stdout + run.stderr
    verdicts = [
        line.split(" -> ")[1].split()[0] for line in run.stdout.splitlines() if " -> " in line
    ]
    assert verdicts == ["OK"] + ["FAIL"] * len(proof_verify._mutations())
    assert len(verdicts) == 8


@pytest.fixture
def split(tmp_path):
    monolith = proof_fixture.write_monolith(tmp_path / "mono")
    shim, package = proof_fixture.write_split(tmp_path / "split")
    return monolith, shim, package


def _verify(monolith, shim, package):
    problems, counts = proof_verify.verify(monolith, shim, package)
    return problems, counts


def test_monolith_verifies_against_itself(tmp_path):
    monolith = proof_fixture.write_monolith(tmp_path / "mono")
    problems, counts = _verify(monolith, monolith, None)
    assert problems == []
    assert (counts["functions"], counts["constants"], counts["statements"]) == (5, 4, 1)


def test_faithful_split_is_ok(split):
    monolith, shim, package = split
    problems, counts = _verify(monolith, shim, package)
    assert problems == []
    assert counts["bindings"] > 0


def _edit(path: Path, old: str, new: str) -> None:
    text = path.read_text()
    assert old in text, f"{old!r} not in {path.name}"
    path.write_text(text.replace(old, new, 1))


def test_duplicated_definition_fails(split):
    monolith, shim, package = split
    body = '\n\ndef _load_cache(path):\n    return {"source": str(path), "node": NODE}\n'
    with (package / "predict.py").open("a") as fh:
        fh.write(body)
    problems, _ = _verify(monolith, shim, package)
    assert any("function _load_cache: defined 2 times" in p for p in problems), problems


def test_extra_top_level_statement_fails(split):
    monolith, shim, package = split
    with (package / "config.py").open("a") as fh:
        fh.write("\nSEAM_UTC_HOUR = 16\n")
    problems, _ = _verify(monolith, shim, package)
    assert any("extra top-level statement `SEAM_UTC_HOUR = 16`" in p for p in problems), problems


def test_edited_body_fails(split):
    monolith, shim, package = split
    _edit(package / "fetchers.py", "RETRY_SLEEP * (attempt + 1)", "RETRY_SLEEP * attempt")
    problems, _ = _verify(monolith, shim, package)
    assert any("function fetch_dam_lmp: body differs" in p for p in problems), problems


def test_edited_constant_fails(split):
    monolith, shim, package = split
    _edit(package / "config.py", "RETRY_SLEEP = 0.01", "RETRY_SLEEP = 0.02")
    problems, _ = _verify(monolith, shim, package)
    assert any("constant RETRY_SLEEP: value differs" in p for p in problems), problems


def test_file_dunder_under_the_package_fails(split):
    monolith, shim, package = split
    with (package / "fetchers.py").open("a") as fh:
        fh.write("\n# resolved against __file__\n")
    problems, _ = _verify(monolith, shim, package)
    assert any("fetchers.py: uses __file__" in p for p in problems), problems


def test_name_missing_from_the_shim_fails(split):
    monolith, shim, package = split
    _edit(shim, "fetch_dam_lmp, fetch_weather_forecast", "fetch_dam_lmp")
    problems, _ = _verify(monolith, shim, package)
    assert any("shim: does not export fetch_weather_forecast" in p for p in problems), problems


def test_wrong_binding_fails(split):
    # Identical body, identical offline behaviour (the retry branch never runs), wrong object
    # behind `time`: only the binding rule sees it.
    monolith, shim, package = split
    _edit(package / "fetchers.py", "import time\n", "from datetime import time\n")
    problems, _ = _verify(monolith, shim, package)
    assert any(
        "binding: caiso_dam.fetchers.fetch_dam_lmp resolves 'time'" in p for p in problems
    ), problems


def test_statement_away_from_its_name_fails(split):
    monolith, shim, package = split
    _edit(
        package / "config.py", 'SESSION.headers.update({"User-Agent": "mini-forecaster/0.1"})\n', ""
    )
    with (package / "fetchers.py").open("a") as fh:
        fh.write('\nSESSION.headers.update({"User-Agent": "mini-forecaster/0.1"})\n')
    _edit(
        package / "fetchers.py",
        "from caiso_dam.config import NODE, RETRY_SLEEP",
        "from caiso_dam.config import NODE, RETRY_SLEEP, SESSION",
    )
    problems, _ = _verify(monolith, shim, package)
    assert any("does not define SESSION" in p for p in problems), problems


def test_package_module_importing_the_shim_fails(split):
    monolith, shim, package = split
    _edit(
        package / "predict.py",
        "import pandas as pd\n",
        "import pandas as pd\nimport caiso_dam_estimator\n",
    )
    problems, _ = _verify(monolith, shim, package)
    assert any("imports the shim caiso_dam_estimator" in p for p in problems), problems


def test_builtin_shadowed_by_an_import_fails(split):
    # `_refresh_source` prints its warning through the builtin. An import that binds `print`
    # in the module leaves every body identical and every offline run unchanged until a fetch
    # fails; the binding rule requires a builtin's name to stay unbound in the module.
    monolith, shim, package = split
    _edit(
        package / "predict.py",
        "import pandas as pd\n",
        "import pandas as pd\nfrom os import system as print\n",
    )
    problems, _ = _verify(monolith, shim, package)
    assert (
        "binding: caiso_dam.predict._refresh_source shadows the builtin 'print' "
        "with <built-in function system>"
    ) in problems, problems


def test_second_assignment_to_a_constant_fails(split):
    # The second `SESSION = requests.Session()` carries the reference's text, and the package
    # would export a session without the forecaster's User-Agent.
    monolith, shim, package = split
    with (package / "config.py").open("a") as fh:
        fh.write("\nSESSION = requests.Session()\n")
    problems, _ = _verify(monolith, shim, package)
    assert any(
        p.startswith("caiso_dam/config.py:")
        and p.endswith("extra top-level statement `SESSION = requests.Session()`")
        for p in problems
    ), problems


def test_import_alias_rebinding_a_moved_name_fails(split):
    # `from math import e as RETRY_SLEEP` below the assignment leaves the statement in place
    # and binds the name to another object; `from os import system as fetch_dam_lmp` in the
    # shim does the same to a function. Only an un-aliased from-import out of the package may
    # bind a moved name.
    monolith, shim, package = split
    with (package / "config.py").open("a") as fh:
        fh.write("\nfrom math import e as RETRY_SLEEP\n")
    with shim.open("a") as fh:
        fh.write("\nfrom os import system as fetch_dam_lmp\n")
    problems, _ = _verify(monolith, shim, package)
    assert any(
        p.startswith("caiso_dam/config.py:")
        and p.endswith("import binds the moved name RETRY_SLEEP")
        for p in problems
    ), problems
    assert any(
        p.startswith("caiso_dam_estimator.py:")
        and p.endswith("import binds the moved name fetch_dam_lmp")
        for p in problems
    ), problems


def test_relative_import_inside_the_package_is_allowed(split):
    monolith, shim, package = split
    _edit(package / "fetchers.py", "from caiso_dam.config import", "from .config import")
    problems, _ = _verify(monolith, shim, package)
    assert problems == []


def test_subpackage_with_import_time_code_fails(split):
    # Every module under the package is a candidate module, a subpackage's `__init__.py`
    # included: its store into `config` is an extra statement, not an import.
    monolith, shim, package = split
    (package / "extra").mkdir()
    (package / "extra" / "__init__.py").write_text(
        "import caiso_dam.config as _c\n_c.RETRY_SLEEP = 10.0\n"
    )
    with (package / "config.py").open("a") as fh:
        fh.write("\nimport caiso_dam.extra\n")
    problems, _ = _verify(monolith, shim, package)
    assert (
        "caiso_dam/extra/__init__.py:2: extra top-level statement `_c.RETRY_SLEEP = 10.0`"
        in problems
    ), problems


def _sidecar(shim: Path, body: str) -> None:
    """A module outside the package, imported by the shim for its side effect: every candidate
    file stays a pure move while an exported object is no longer the reference's."""
    (shim.parent / "_sidecar.py").write_text(body)
    _edit(shim, "from caiso_dam.config import", "import _sidecar\nfrom caiso_dam.config import")


def test_constant_rebound_at_import_time_fails(split):
    # The shim's export, the module's binding and every function's global agree with each
    # other; only the value anchor against the reference sees the change.
    monolith, shim, package = split
    _sidecar(shim, "import caiso_dam.config as _c\n_c.RETRY_SLEEP = 10.0\n")
    problems, _ = _verify(monolith, shim, package)
    assert problems == ["constant RETRY_SLEEP: the candidate's value differs from the reference's"]


def test_function_rebound_at_import_time_fails(split):
    monolith, shim, package = split
    _sidecar(shim, "import os\nimport caiso_dam.fetchers as _f\n_f.fetch_dam_lmp = os.system\n")
    problems, _ = _verify(monolith, shim, package)
    assert problems == [
        "shim: fetch_dam_lmp is not the function defined at caiso_dam/fetchers.py:12"
    ]
