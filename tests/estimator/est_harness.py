"""Shared harness for the forecaster tests: temp trees, subprocess runs with sockets blocked,
the frozen-clock driver, the anchor fixture and the byte-level comparison of two runs.

The forecaster is exercised the way production runs it, as `python caiso_dam_estimator.py ...`
in a working directory that holds `data/`, `models/`, `forecasts/` and `routing.json`. Commands
that only read run on a tree of symlinks to the repository's data; `predict` and `evaluate`
write under their data and output directories, so they run on a copy.

The frozen driver's patch mechanism (`PATCH_TARGETS`, `patch_everywhere`, `estimator_modules`)
lives in `est_frozen_driver.py`, which has no test-only imports, and is re-exported here. When
the forecaster becomes a package, the patch-target list is the one thing here that may change.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path
from subprocess import CompletedProcess

import pytest
from est_frozen_driver import PATCH_TARGETS, estimator_modules, patch_everywhere

__all__ = [
    "ANCHOR_COMMIT",
    "CANDIDATE",
    "PATCH_TARGETS",
    "REFERENCE",
    "REPO_ROOT",
    "anchor_tree",
    "assert_same_run",
    "copied_tree",
    "estimator_modules",
    "patch_everywhere",
    "read_only_tree",
    "run_cli",
    "run_frozen",
    "saved_forecast_paths",
    "script_copy",
]

REPO_ROOT = Path(__file__).resolve().parents[2]
# The commit whose data the anchors replay: the last production issue before it reproduces
# byte for byte on its caches. Move it to an issue made by the new code after an intentional
# forecaster change (see test_est_anchors.py).
ANCHOR_COMMIT = "9fd837663b2a7c750690bddb0a6578b8eafc70d9"
REFERENCE = REPO_ROOT / "tests" / "refactor_proof" / "reference" / "caiso_dam_estimator_9fd8376.py"
CANDIDATE = REPO_ROOT / "caiso_dam_estimator.py"
DRIVER = Path(__file__).resolve().with_name("est_frozen_driver.py")

STATE_DIRS = ("data", "models", "forecasts")
PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
SAVED_LINE = re.compile(r"^\[predict\] saved (?P<csv>\S+) and (?P<png>\S+)$", re.MULTILINE)

# A sitecustomize on PYTHONPATH blocks sockets in every child interpreter. It is written to a
# temp directory at import time, never committed: a root-level sitecustomize.py would apply to
# production too.
_NONET_DIR = Path(tempfile.mkdtemp(prefix="caiso-nonet-"))
(_NONET_DIR / "sitecustomize.py").write_text(
    "import socket\n"
    "def _blocked(*a, **k):\n"
    "    raise RuntimeError('network access is blocked in this test process')\n"
    "socket.socket.connect = _blocked\n"
    "socket.socket.connect_ex = _blocked\n"
    "socket.create_connection = _blocked\n"
    "socket.getaddrinfo = _blocked\n"
)
_MPL_DIR = os.environ.get("MPLCONFIGDIR") or tempfile.mkdtemp(prefix="caiso-mpl-")


def _child_env() -> dict[str, str]:
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join(
        p for p in (str(_NONET_DIR), env.get("PYTHONPATH", "")) if p
    )
    env["OMP_NUM_THREADS"] = "1"
    env["MPLCONFIGDIR"] = _MPL_DIR
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["COLUMNS"] = "80"  # argparse wraps help text by the terminal width
    return env


def read_only_tree(tmp_path: Path) -> Path:
    """A working directory for commands that only read `data/` and `models/`: both are
    symlinks into the repository, `forecasts/` and `routing.json` are copies (replay and
    backtest write there)."""
    tmp_path.mkdir(parents=True, exist_ok=True)
    (tmp_path / "data").symlink_to(REPO_ROOT / "data", target_is_directory=True)
    (tmp_path / "models").symlink_to(REPO_ROOT / "models", target_is_directory=True)
    shutil.copytree(REPO_ROOT / "forecasts", tmp_path / "forecasts")
    shutil.copy2(REPO_ROOT / "routing.json", tmp_path / "routing.json")
    return tmp_path


def copied_tree(tmp_path: Path, source: Path = REPO_ROOT) -> Path:
    """A working directory for `predict` and `evaluate`, which write under `--data-dir` and
    `--out-dir`: `data/` and `forecasts/` are copies of `source`'s, `models/` a symlink."""
    tmp_path.mkdir(parents=True, exist_ok=True)
    shutil.copytree(source / "data", tmp_path / "data")
    shutil.copytree(source / "forecasts", tmp_path / "forecasts")
    (tmp_path / "models").symlink_to(source / "models", target_is_directory=True)
    shutil.copy2(source / "routing.json", tmp_path / "routing.json")
    return tmp_path


def _history_repo() -> Path:
    return Path(os.environ.get("CAISO_HISTORY_REPO") or REPO_ROOT)


@pytest.fixture(scope="session")
def anchor_tree(tmp_path_factory) -> Path:
    """`data/`, `models/`, `forecasts/` and `routing.json` as committed at ANCHOR_COMMIT,
    extracted once per session with `git archive`. Skips, with the reason, when the commit is
    not reachable: a shallow clone or a clean export has no history, and CAISO_HISTORY_REPO
    then names a repository that has it."""
    repo = _history_repo()
    env = dict(os.environ, GIT_OPTIONAL_LOCKS="0")
    probe = subprocess.run(
        ["git", "-C", str(repo), "cat-file", "-e", f"{ANCHOR_COMMIT}^{{commit}}"],
        capture_output=True,
        text=True,
        env=env,
    )
    if probe.returncode != 0:
        pytest.skip(
            f"anchor commit {ANCHOR_COMMIT[:7]} is not reachable from {repo}; "
            "set CAISO_HISTORY_REPO to a repository with history (or fetch the full history)"
        )
    dest = tmp_path_factory.mktemp("anchor")
    archive = dest / "anchor.tar"
    subprocess.run(
        [
            "git",
            "-C",
            str(repo),
            "archive",
            "--format=tar",
            "-o",
            str(archive),
            ANCHOR_COMMIT,
            *STATE_DIRS,
            "routing.json",
        ],
        check=True,
        capture_output=True,
        text=True,
        env=env,
    )
    with tarfile.open(archive) as tar:
        tar.extractall(dest, filter="data")
    archive.unlink()
    return dest


def script_copy(tmp_path: Path, source: Path) -> Path:
    """A copy of `source` named `caiso_dam_estimator.py` in `tmp_path`: argparse prints the
    script name in usage and help, and wraps by its length, so the reference copy must run
    under the candidate's name."""
    tmp_path.mkdir(parents=True, exist_ok=True)
    target = tmp_path / "caiso_dam_estimator.py"
    shutil.copy2(source, target)
    return target


def run_cli(script: Path, argv: list[str], cwd: Path, *, timeout: int = 900) -> CompletedProcess:
    """`python -u <script> <argv>` in `cwd`, one thread, sockets blocked, output captured."""
    return subprocess.run(
        [sys.executable, "-u", str(script), *argv],
        cwd=cwd,
        env=_child_env(),
        capture_output=True,
        text=True,
        timeout=timeout,
    )


GLOBAL_FLAGS = {"--node", "--data-dir", "--model-dir", "--out-dir", "--weather-source"}


def _estimator_argv(mode: str, argv: list[str]) -> list[str]:
    """Global flags belong before the subcommand, the subcommand's own after it."""
    before, after, i = [], [], 0
    while i < len(argv):
        if argv[i] in GLOBAL_FLAGS:
            before += argv[i : i + 2]
            i += 2
        else:
            after.append(argv[i])
            i += 1
    return [*before, mode, *after]


def run_frozen(
    script: Path,
    mode: str,
    now_utc: str,
    snapshot: Path | None,
    argv: list[str],
    cwd: Path,
) -> CompletedProcess:
    """One `predict` or `evaluate` through the frozen driver: clock at `now_utc`, the network
    functions replaced by the caches and `snapshot`, sockets blocked."""
    cmd = [sys.executable, "-u", str(DRIVER), "--script", str(script), "--now", now_utc]
    if snapshot is not None:
        cmd += ["--snapshot", str(snapshot)]
    cmd += ["--", *_estimator_argv(mode, argv)]
    return subprocess.run(
        cmd,
        cwd=cwd,
        env=_child_env(),
        capture_output=True,
        text=True,
        timeout=900,
    )


def saved_forecast_paths(stdout: str) -> tuple[str, str]:
    """The CSV and PNG named in the `[predict] saved <csv> and <png>` log line, as printed
    (relative to the working directory unless `--out-dir` was absolute). The name is read from
    the log because `_emit_forecast` switches to a `.reissue-<stamp>Z` name when a pre-deadline
    issue for the target already exists."""
    matches = SAVED_LINE.findall(stdout)
    if len(matches) != 1:
        raise AssertionError(f"expected one '[predict] saved' line, found {len(matches)}")
    return matches[0]


def _show(label: str, text: str, limit: int = 4000) -> str:
    return f"--- {label} ---\n{text[-limit:]}"


def assert_same_run(
    ref: CompletedProcess,
    cand: CompletedProcess,
    ref_dir: Path,
    cand_dir: Path,
    files: list[str],
    *,
    json_ignore: tuple[str, ...] = (),
) -> None:
    """Byte-identical stdout and the same exit code, and each named file identical in both
    trees. PNG bytes depend on the matplotlib build, so a PNG is checked for existence and its
    magic bytes; a JSON file is compared as parsed data minus `json_ignore` keys."""
    assert ref.returncode == cand.returncode, (
        f"exit codes differ: reference {ref.returncode}, candidate {cand.returncode}\n"
        f"{_show('reference stderr', ref.stderr)}\n{_show('candidate stderr', cand.stderr)}"
    )
    assert ref.returncode == 0, f"both runs failed\n{_show('stderr', cand.stderr)}"
    if ref.stdout != cand.stdout:
        ref_lines, cand_lines = ref.stdout.splitlines(), cand.stdout.splitlines()
        first = next(
            (i for i, (a, b) in enumerate(zip(ref_lines, cand_lines, strict=False)) if a != b),
            min(len(ref_lines), len(cand_lines)),
        )
        raise AssertionError(
            f"stdout differs at line {first + 1}:\n"
            f"  reference: {ref_lines[first] if first < len(ref_lines) else '<end>'!r}\n"
            f"  candidate: {cand_lines[first] if first < len(cand_lines) else '<end>'!r}"
        )
    for name in files:
        a, b = ref_dir / name, cand_dir / name
        assert a.is_file(), f"reference run did not write {name}"
        assert b.is_file(), f"candidate run did not write {name}"
        if a.suffix == ".png":
            assert a.read_bytes()[:8] == PNG_MAGIC and b.read_bytes()[:8] == PNG_MAGIC, name
        elif a.suffix == ".json":
            da, db = json.loads(a.read_text()), json.loads(b.read_text())
            for key in json_ignore:
                da.pop(key, None)
                db.pop(key, None)
            assert da == db, f"{name} differs (ignoring {json_ignore})"
        else:
            assert a.read_bytes() == b.read_bytes(), f"{name} differs between the two runs"
