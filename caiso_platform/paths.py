"""Where things live. Paths are anchored on the repo root, with environment overrides so tests
and ad hoc builds can redirect every input and output."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
NODE = "TH_SP15_GEN-APND"


@dataclass(frozen=True)
class BuildContext:
    repo_root: Path
    data_dir: Path
    forecasts_dir: Path
    models_dir: Path
    lake_raw_dir: Path
    derived_dir: Path
    warehouse_dir: Path
    seeds_dir: Path
    duckdb_path: Path
    node: str = NODE


def _env_path(name: str, default: Path) -> Path:
    value = os.environ.get(name)
    return Path(value).resolve() if value else default


def default_context() -> BuildContext:
    root = REPO_ROOT
    warehouse = root / "warehouse"
    return BuildContext(
        repo_root=root,
        data_dir=_env_path("CAISO_DATA_DIR", root / "data"),
        forecasts_dir=_env_path("CAISO_FORECASTS_DIR", root / "forecasts"),
        models_dir=_env_path("CAISO_MODELS_DIR", root / "models"),
        lake_raw_dir=_env_path("CAISO_LAKE_RAW_DIR", root / "lake" / "raw"),
        derived_dir=_env_path("CAISO_DERIVED_DIR", root / "lake" / "derived"),
        warehouse_dir=warehouse,
        seeds_dir=warehouse / "seeds",
        duckdb_path=_env_path("CAISO_DUCKDB_PATH", warehouse / "caiso.duckdb"),
    )
