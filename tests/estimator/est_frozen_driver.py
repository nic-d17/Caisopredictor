"""Run one `predict` or `evaluate` of the forecaster offline, with a frozen clock.

The driver loads a forecaster script by path, then replaces four names in every loaded
forecaster module that defines them: `pd` (a pandas proxy whose `Timestamp.now()` returns the
frozen instant), `_refresh_source` and `fetch_dam_lmp` (return the cache instead of fetching)
and `fetch_weather_forecast` (returns a saved weather snapshot). Sockets are blocked first, so
a path that still tries the network fails loudly. With the same caches, snapshot and instant,
a past production issue is reproduced byte for byte; two scripts run this way are comparable.

Patching is by name in every module, not on the facade only: `caiso_dam_estimator.py` may be a
thin shim over `caiso_dam.*`, and a module resolves a global in its own namespace, so a patch
that reaches the facade alone would silently stop applying. Every patch must hit at least one
module or the run aborts.

    python est_frozen_driver.py --script caiso_dam_estimator.py --now 2026-08-26T16:55:49+00:00 \\
        --snapshot data/wx_snapshots/wx_20260826T1655Z_2026-08-27.csv -- --out-dir issue predict

Only the standard library is imported at module level: the driver also runs in an environment
built from requirements.txt alone (the issue rehearsal), where neither pytest nor the test
harness is available.
"""

from __future__ import annotations

import argparse
import importlib.util
import socket
import sys
import types
from pathlib import Path


def block_sockets() -> None:
    """Turn every connection attempt in this process into an error."""

    def _blocked(*args, **kwargs):
        raise RuntimeError("network access is blocked in this process")

    socket.socket.connect = _blocked
    socket.socket.connect_ex = _blocked
    socket.create_connection = _blocked
    socket.getaddrinfo = _blocked


def load_script(path: Path) -> types.ModuleType:
    """Import a forecaster script by path, the way `python <script>` would see it: the script's
    directory first on sys.path, so a shim finds its package next to it."""
    path = Path(path).resolve()
    sys.path.insert(0, str(path.parent))
    spec = importlib.util.spec_from_file_location(path.stem, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[path.stem] = module
    spec.loader.exec_module(module)
    return module


def estimator_modules(script: types.ModuleType | None = None) -> list[types.ModuleType]:
    """The loaded script module plus every `sys.modules` entry named `caiso_dam*`."""
    modules = [] if script is None else [script]
    for name, module in list(sys.modules.items()):
        if name.startswith("caiso_dam") and module is not None and module is not script:
            modules.append(module)
    return modules


def patch_everywhere(name: str, value, modules) -> int:
    """Rebind `name` to `value` in every module of `modules` that defines it; return the count."""
    hit = 0
    for module in modules:
        if name in vars(module):
            setattr(module, name, value)
            hit += 1
    return hit


class FrozenContext:
    """What the replacement objects need: the instant, the snapshot and the script's own cache
    loader (so the stubs read exactly what the forecaster would)."""

    def __init__(self, now_utc: str, snapshot: Path | None, script: types.ModuleType):
        self.now_utc = now_utc
        self.snapshot = None if snapshot is None else Path(snapshot)
        self.script = script


def _clock_proxy(ctx: FrozenContext):
    import pandas as real_pd

    frozen = real_pd.Timestamp(ctx.now_utc)
    if frozen.tzinfo is None:
        raise SystemExit("--now must carry a UTC offset, e.g. 2026-08-26T16:55:49+00:00")

    class _Timestamp:
        def __call__(self, *args, **kwargs):
            return real_pd.Timestamp(*args, **kwargs)

        @staticmethod
        def now(tz=None):
            return frozen.tz_convert(tz) if tz is not None else frozen.tz_localize(None)

        def __getattr__(self, attr):
            return getattr(real_pd.Timestamp, attr)

    class _Pandas:
        Timestamp = _Timestamp()

        def __getattr__(self, attr):
            return getattr(real_pd, attr)

    return _Pandas()


def _cache_refresh(ctx: FrozenContext):
    load = ctx.script._load_cache

    def _refresh_source(label, cache_name, fetcher, node_args, start, end, data_dir):
        return load(data_dir / f"{cache_name}.csv")

    return _refresh_source


def _cache_lmp(ctx: FrozenContext):
    load = ctx.script._load_cache

    def fetch_dam_lmp(node, start, end, data_dir):
        return load(data_dir / f"lmp_{node}.csv")

    return fetch_dam_lmp


def _snapshot_forecast(ctx: FrozenContext):
    load = ctx.script._load_cache

    def fetch_weather_forecast(**kwargs):
        if ctx.snapshot is None:
            raise RuntimeError("frozen driver: this run was started without a weather snapshot")
        return load(ctx.snapshot)

    return fetch_weather_forecast


# name -> builder of its replacement. Every name is patched in every loaded forecaster module
# that defines it, and each must be found at least once.
PATCH_TARGETS = {
    "pd": _clock_proxy,
    "_refresh_source": _cache_refresh,
    "fetch_dam_lmp": _cache_lmp,
    "fetch_weather_forecast": _snapshot_forecast,
}


def apply_patches(ctx: FrozenContext) -> dict[str, list[str]]:
    """Patch every target in every loaded forecaster module; name -> modules reached."""
    modules = estimator_modules(ctx.script)
    hits = {}
    for name, build in PATCH_TARGETS.items():
        reached = [m.__name__ for m in modules if name in vars(m)]
        if patch_everywhere(name, build(ctx), modules) == 0:
            raise RuntimeError(
                f"frozen driver: no loaded forecaster module defines {name!r}; "
                f"modules seen: {[m.__name__ for m in modules]}"
            )
        hits[name] = reached
    return hits


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--script", required=True, help="forecaster script to load by path")
    parser.add_argument("--now", required=True, help="frozen instant, ISO 8601 with offset")
    parser.add_argument("--snapshot", default=None, help="saved weather snapshot CSV")
    parser.add_argument(
        "estimator_argv", nargs=argparse.REMAINDER, help="arguments for the forecaster, after `--`"
    )
    args = parser.parse_args(argv)
    estimator_argv = args.estimator_argv
    if estimator_argv[:1] == ["--"]:
        estimator_argv = estimator_argv[1:]

    block_sockets()
    script = load_script(Path(args.script))
    hits = apply_patches(FrozenContext(args.now, args.snapshot, script))
    for name, reached in hits.items():
        print(f"[frozen] {name} -> {', '.join(reached)}", file=sys.stderr)
    sys.argv = [Path(args.script).name, *estimator_argv]
    return script.main()


if __name__ == "__main__":
    sys.exit(main())
