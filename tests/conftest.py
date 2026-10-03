"""Test-session isolation.

Imports only the standard library and pytest, so it loads in the issue-path environment
(requirements.txt and pytest, nothing else). Everything below runs at import time, before any
test module can import prefect: isolation set inside a fixture is too late, because a module
imported at collection time would already have seen a logged-in Prefect Cloud profile.
"""

import os
import tempfile

import pytest

os.environ.pop("PREFECT_API_URL", None)
os.environ.pop("PREFECT_API_KEY", None)
os.environ["PREFECT_HOME"] = tempfile.mkdtemp(prefix="prefect-home-")
os.environ.setdefault("PREFECT_LOGGING_LEVEL", "WARNING")
os.environ["MPLCONFIGDIR"] = tempfile.mkdtemp(prefix="mpl-")
# One thread: deterministic, immune to oversubscription when suites run side by side, and the
# fastest setting measured for the gradient-boosting models.
os.environ["OMP_NUM_THREADS"] = "1"
os.environ["PYTHONDONTWRITEBYTECODE"] = "1"
os.environ["FLYTE_LOCAL_CACHE_ENABLED"] = "false"
os.environ["DBT_SEND_ANONYMOUS_USAGE_STATS"] = "false"


@pytest.fixture(scope="session")
def prefect_harness():
    """One ephemeral Prefect API for the whole session, shared by every test that runs a flow.
    Two harnesses in one process contend for the same SQLite file, so this is the only one.
    Prefect is imported here, not at module top, so this file loads without it."""
    pytest.importorskip("prefect")
    from prefect.testing.utilities import prefect_test_harness

    with prefect_test_harness(server_startup_timeout=60):
        yield
