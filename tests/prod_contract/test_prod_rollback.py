"""`scripts/rollback_merge.sh` rehearsed on a temporary repository pair: a bare origin, a
checkout of main holding the merge to revert plus two unrelated dirty tracked files, and a
second clone standing in for the forecast loop's runner, which has pushed a data commit on
top of the merge. The script must take that commit in, revert the merge and push; from a
checkout on another branch it must refuse before touching the network. The remote is
asserted to be under the temp directory before anything runs."""

import os
import subprocess
from pathlib import Path

import pytest
from est_harness import REPO_ROOT

SCRIPT = REPO_ROOT / "scripts" / "rollback_merge.sh"
GIT_ENV = {
    **os.environ,
    "GIT_AUTHOR_NAME": "rehearsal",
    "GIT_AUTHOR_EMAIL": "rehearsal@localhost",
    "GIT_COMMITTER_NAME": "rehearsal",
    "GIT_COMMITTER_EMAIL": "rehearsal@localhost",
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_NOSYSTEM": "1",
}


def git(cwd: Path, *args: str, check: bool = True) -> str:
    run = subprocess.run(
        ["git", *args], cwd=cwd, env=GIT_ENV, capture_output=True, text=True, check=check
    )
    return run.stdout.strip()


def commit_file(cwd: Path, name: str, text: str, message: str) -> str:
    path = cwd / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    git(cwd, "add", name)
    git(cwd, "commit", "-q", "-m", message)
    return git(cwd, "rev-parse", "HEAD")


@pytest.fixture
def repos(tmp_path):
    """origin (bare), `checkout` on main with merge commit `merge` and two dirty tracked
    files, and `runner` which pushed a data commit after the merge."""
    origin = tmp_path / "origin.git"
    git(tmp_path, "init", "-q", "--bare", "-b", "main", str(origin))

    checkout = tmp_path / "checkout"
    git(tmp_path, "clone", "-q", str(origin), str(checkout))
    git(checkout, "switch", "-q", "-c", "main")
    commit_file(checkout, "caiso_dam_estimator.py", "print('monolith')\n", "Base")
    commit_file(checkout, ".DS_Store", "finder\n", "Finder noise")
    commit_file(checkout, "tasks/scheduled_tasks.lock", "lock\n", "Lock file")
    commit_file(checkout, "data/scorecard.csv", "date,mae\n", "Scorecard")
    git(checkout, "switch", "-q", "-c", "data-platform")
    commit_file(checkout, "caiso_dam/__init__.py", '"""package"""\n', "Split the forecaster")
    commit_file(checkout, "caiso_dam_estimator.py", "from caiso_dam import *\n", "Shim")
    git(checkout, "switch", "-q", "main")
    git(checkout, "merge", "-q", "--no-ff", "--no-edit", "data-platform")
    merge = git(checkout, "rev-parse", "HEAD")
    git(checkout, "push", "-q", "-u", "origin", "main")
    (checkout / ".DS_Store").write_text("finder again\n")
    (checkout / "tasks" / "scheduled_tasks.lock").write_text("lock again\n")

    runner = tmp_path / "runner"
    git(tmp_path, "clone", "-q", str(origin), str(runner))
    data_commit = commit_file(
        runner, "data/scorecard.csv", "date,mae\n2026-10-03,4.1\n", "Daily loop"
    )
    git(runner, "push", "-q", "origin", "main")

    assert git(checkout, "remote", "get-url", "origin").startswith(str(tmp_path))
    return {"origin": origin, "checkout": checkout, "merge": merge, "data_commit": data_commit}


def run_script(cwd: Path, sha: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["bash", str(SCRIPT), sha], cwd=cwd, env=GIT_ENV, capture_output=True, text=True
    )


def test_rollback_takes_in_the_runner_commit_reverts_and_pushes(repos):
    checkout, origin = repos["checkout"], repos["origin"]
    run = run_script(checkout, repos["merge"])
    assert run.returncode == 0, run.stdout + run.stderr
    assert [ln for ln in run.stdout.splitlines() if ln.startswith("== ")] == [
        "== git fetch origin main",
        "== git merge --no-edit origin/main",
        f"== git revert -m 1 --no-edit {repos['merge']}",
        "== git push origin HEAD:main",
        f"== reverted {repos['merge']} on main",
    ]
    tip = git(origin, "rev-parse", "main")
    assert git(origin, "log", "-1", "--format=%s", tip).startswith('Revert "Merge branch')
    assert git(origin, "rev-parse", f"{tip}^") == repos["data_commit"]
    files = git(origin, "ls-tree", "-r", "--name-only", tip).splitlines()
    assert "caiso_dam/__init__.py" not in files and "data/scorecard.csv" in files
    assert git(origin, "show", f"{tip}:caiso_dam_estimator.py") == "print('monolith')"
    assert git(origin, "show", f"{tip}:data/scorecard.csv") == "date,mae\n2026-10-03,4.1"
    # The unrelated dirty files were neither committed nor reset.
    dirty = sorted(ln.split() for ln in git(checkout, "status", "--porcelain").splitlines())
    assert dirty == [["M", ".DS_Store"], ["M", "tasks/scheduled_tasks.lock"]]


def test_rollback_refuses_from_another_branch_before_fetching(repos):
    checkout, origin = repos["checkout"], repos["origin"]
    before = git(origin, "rev-parse", "main")
    git(checkout, "switch", "-q", "data-platform")
    run = run_script(checkout, repos["merge"])
    assert run.returncode == 2
    assert "refusing to run from 'data-platform'" in run.stderr
    assert "== git fetch" not in run.stdout
    assert not (checkout / ".git" / "FETCH_HEAD").exists()
    assert git(origin, "rev-parse", "main") == before


def test_rollback_rejects_an_unknown_commit(repos):
    run = run_script(repos["checkout"], "0" * 40)
    assert run.returncode == 2 and "unknown commit" in run.stderr
