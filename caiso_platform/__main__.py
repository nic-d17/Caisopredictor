"""python -m caiso_platform <command> ...

Commands resolve lazily, so a missing optional dependency of one command cannot break another.
"""

from __future__ import annotations

import importlib
import sys

COMMANDS = {
    "build": "caiso_platform.build:main",
    "facts": "caiso_platform.build:facts_main",
    "dbt": "caiso_platform.build:dbt_main",
    "ingest": "caiso_platform.ingest.cli:main",
    "simulate": "caiso_platform.sim.cli:main",
    "report": "caiso_platform.report:main",
    "catalog": "caiso_platform.catalog:main",
}


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if not argv or argv[0] in ("-h", "--help"):
        print("usage: python -m caiso_platform {" + ",".join(COMMANDS) + "} ...")
        return 0 if argv else 2
    if argv[0] not in COMMANDS:
        print(f"unknown command {argv[0]!r}; choose from {sorted(COMMANDS)}", file=sys.stderr)
        return 2
    module, _, attr = COMMANDS[argv[0]].partition(":")
    return int(getattr(importlib.import_module(module), attr)(argv[1:]) or 0)


if __name__ == "__main__":
    sys.exit(main())
