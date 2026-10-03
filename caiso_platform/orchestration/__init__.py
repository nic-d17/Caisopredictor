"""Thin orchestrators around the ingest core and the build: the Prefect platform flows
(`prefect_flows`), the flytekit variant (`flyte_workflows`) and the orchestrator-free summary
writer (`summary`) they share.

Prefect isolation, enforced here rather than assumed. A logged-in profile under `~/.prefect`
supplies a Cloud API URL and key to any process that imports Prefect without an explicit home,
and the platform flows must never land in the workspace that holds the production deployment.
So, before anything imports Prefect: when `PREFECT_HOME` is not set (the Makefile and the test
session set a private one, which then stays in effect), `PREFECT_API_URL` is not set and
`CAISO_PLATFORM_USE_PREFECT_PROFILE` is not `1`, this package points `PREFECT_HOME` at a fresh
temporary directory and drops `PREFECT_API_KEY`, so a bare interpreter runs the flows against an
ephemeral local API. To run them against a chosen profile on purpose, set
`CAISO_PLATFORM_USE_PREFECT_PROFILE=1` or give `PREFECT_API_URL` explicitly.
"""

from __future__ import annotations

import os
import tempfile


def _isolate_prefect() -> None:
    if "PREFECT_HOME" in os.environ or "PREFECT_API_URL" in os.environ:
        return
    if os.environ.get("CAISO_PLATFORM_USE_PREFECT_PROFILE") == "1":
        return
    os.environ["PREFECT_HOME"] = tempfile.mkdtemp(prefix="caiso-prefect-")
    os.environ.pop("PREFECT_API_KEY", None)


_isolate_prefect()
