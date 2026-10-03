"""A miniature forecaster and a generator that splits it into a package plus a shim.

The real package split is proven with `proof_verify.py` and replayed with the frozen driver.
Both have logic that only runs when a package exists (`--package`, patches reaching a
submodule, the shim identity check, the binding rule). This fixture gives that logic a
package to run on: a monolith of the same shape (constants, a session with a header update,
cached fetchers with `time.sleep` retries, a clock read through `pd.Timestamp.now`, a `main`)
and a mechanical split of it into three modules, written to a temp directory by the tests.
"""

from __future__ import annotations

import ast
from pathlib import Path

MONOLITH = '''#!/usr/bin/env python3
"""A miniature forecaster: constants, retrying fetchers, a clock and a main."""
from __future__ import annotations

import sys
import time
from pathlib import Path

import pandas as pd
import requests

LA_TZ = "America/Los_Angeles"
RETRY_SLEEP = 0.01   # seconds between attempts
NODE = "TH_SP15_GEN-APND"

SESSION = requests.Session()
SESSION.headers.update({"User-Agent": "mini-forecaster/0.1"})


def _load_cache(path):
    return {"source": str(path), "node": NODE}


def fetch_dam_lmp(node, start, end, data_dir):
    for attempt in range(3):
        time.sleep(RETRY_SLEEP * (attempt + 1))
    raise RuntimeError(f"OASIS unreachable for {node}")


def fetch_weather_forecast(forecast_days=7, past_days=2):
    time.sleep(RETRY_SLEEP)
    raise RuntimeError(f"Open-Meteo unreachable ({forecast_days} days)")


def _refresh_source(label, cache_name, fetcher, node_args, start, end, data_dir):
    try:
        return fetcher(*node_args, start, end, data_dir)
    except Exception as e:
        print(f"[predict] WARNING: {label} refresh failed ({e}); using cached data")
        return _load_cache(data_dir / f"{cache_name}.csv")


def main():
    now = pd.Timestamp.now(tz="UTC")
    lmp = _refresh_source("lag", f"lmp_{NODE}", fetch_dam_lmp, (NODE,), None, None, Path("data"))
    wx = fetch_weather_forecast(forecast_days=3)
    print(f"[predict] issued {now.isoformat()} lmp={lmp['source']} wx={wx['source']} tz={LA_TZ}")


if __name__ == "__main__":
    sys.exit(main())
'''

# module -> the names it receives; the SESSION statement follows SESSION.
MAPPING = {
    "config": ["LA_TZ", "RETRY_SLEEP", "NODE", "SESSION"],
    "fetchers": ["_load_cache", "fetch_dam_lmp", "fetch_weather_forecast"],
    "predict": ["_refresh_source", "main"],
}


def write_monolith(directory: Path) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "caiso_dam_estimator.py"
    path.write_text(MONOLITH)
    return path


def _owner(node: ast.stmt) -> str:
    if isinstance(node, ast.FunctionDef):
        return node.name
    if isinstance(node, ast.Assign):
        return next(n.id for n in ast.walk(node.targets[0]) if isinstance(n, ast.Name))
    expr = node.value
    while isinstance(expr, (ast.Call, ast.Attribute)):
        expr = expr.func if isinstance(expr, ast.Call) else expr.value
    return expr.id


def split_monolith(source: str, mapping: dict[str, list[str]], package: Path, shim: Path) -> None:
    """Move every top-level definition of `source` into `package/<module>.py` as `mapping`
    says, each with the imports it needs, and write a shim that re-exports every name."""
    tree = ast.parse(source)
    lines = source.splitlines(keepends=True)
    segment = lambda node: ast.get_source_segment(source, node)  # noqa: E731
    docstring = segment(tree.body[0])
    imports = [n for n in tree.body if isinstance(n, (ast.Import, ast.ImportFrom))]
    import_text = {}
    for node in imports:
        if isinstance(node, ast.ImportFrom) and node.module == "__future__":
            continue
        for alias in node.names:
            import_text[alias.asname or alias.name.split(".")[0]] = segment(node)
    name_to_module = {name: module for module, names in mapping.items() for name in names}
    main_block = tree.body[-1]

    chunks: dict[str, list[str]] = {m: [] for m in mapping}
    needs: dict[str, set[str]] = {m: set() for m in mapping}
    for node in tree.body[1:-1]:
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            continue
        module = name_to_module[_owner(node)]
        chunks[module].append(segment(node))
        needs[module] |= {
            n.id for n in ast.walk(node) if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Load)
        }

    package.mkdir(parents=True, exist_ok=True)
    (package / "__init__.py").write_text(
        f'"""{package.name}: the miniature forecaster as a package."""\n'
    )
    for module, parts in chunks.items():
        own = set(mapping[module])
        std = sorted({import_text[n] for n in needs[module] if n in import_text})
        internal: dict[str, list[str]] = {}
        for name in sorted(needs[module]):
            other = name_to_module.get(name)
            if other is not None and other != module and name not in own:
                internal.setdefault(other, []).append(name)
        out = [
            f'"""{module}: moved from the monolith."""\n',
            "from __future__ import annotations\n\n",
        ]
        out += [s + "\n" for s in std]
        out += [
            f"from {package.name}.{m} import {', '.join(names)}\n"
            for m, names in sorted(internal.items())
        ]
        out.append("\n\n" + "\n\n\n".join(parts) + "\n")
        (package / f"{module}.py").write_text("".join(out))

    first_import, last_import = imports[0].lineno, max(n.end_lineno for n in imports)
    out = [lines[0], docstring + "\n", *lines[first_import - 1 : last_import], "\n"]
    for module, names in mapping.items():
        out.append(f"from {package.name}.{module} import {', '.join(names)}\n")
    out += ["\n\n", segment(main_block) + "\n"]
    shim.write_text("".join(out))


def write_split(directory: Path) -> tuple[Path, Path]:
    """The split of MONOLITH under `directory`: returns (shim, package)."""
    shim, package = directory / "caiso_dam_estimator.py", directory / "caiso_dam"
    split_monolith(MONOLITH, MAPPING, package, shim)
    return shim, package
