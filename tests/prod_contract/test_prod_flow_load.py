"""The Prefect deployment loads the flow the way the managed runner does: the process starts
in an unrelated directory, changes into the clone root and loads the relative entrypoint
`flows.py:caiso_daily_loop`. Run in a subprocess so the import happens fresh and the
settings come from the isolated PREFECT_HOME of the test session."""

import subprocess
import sys

import pytest
from est_harness import REPO_ROOT

LOADER = """
import os, sys
os.chdir(sys.argv[1])
from prefect.flows import load_flow_from_entrypoint
flow = load_flow_from_entrypoint("flows.py:caiso_daily_loop", use_placeholder_flow=False)
print(flow.name)
"""


def test_flow_loads_from_a_foreign_cwd(tmp_path):
    pytest.importorskip("prefect")
    run = subprocess.run(
        [sys.executable, "-c", LOADER, str(REPO_ROOT)],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=300,
    )
    assert run.returncode == 0, run.stderr
    assert run.stdout.strip().splitlines()[-1] == "caiso-daily-loop"
