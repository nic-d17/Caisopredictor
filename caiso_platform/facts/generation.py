"""Resource-generation fact step: simulate every `supply_resources` row over the committed
weather and land `resource_generation.parquet` (MW per hour) and `resource_registry.parquet`
(what was simulated, from which weather, with which parameters).

Megawatts only. The warehouse joins the generation to the day-ahead price, applies each supply
strategy's offer floor and computes revenue, capacity factor and value factor in SQL.
"""

from __future__ import annotations

import json
from dataclasses import asdict

import pandas as pd

from caiso_platform import schemas
from caiso_platform.io import FactResult, write_parquet
from caiso_platform.paths import BuildContext
from caiso_platform.sim import plant

TABLES = (
    "resource_generation",
    "resource_registry",
)


def read_sites(ctx: BuildContext) -> pd.DataFrame:
    """`lake/raw/resource_weather/sites.csv` indexed by (site, kind); empty when absent."""
    path = schemas.raw_path("resource_wx_sites", ctx.lake_raw_dir, ctx.node)
    columns = list(schemas.RAW["resource_wx_sites"].columns)
    sites = pd.read_csv(path) if path.exists() else pd.DataFrame(columns=columns)
    return sites.set_index(["site", "kind"])


def registry_row(
    spec: plant.SolarSpec | plant.WindSpec,
    generation: pd.Series,
    *,
    origin: str,
    node: str,
    sites: pd.DataFrame,
) -> dict:
    """One `resource_registry` row: the spec as JSON, the grid cell and model behind the
    weather (from `sites.csv`, null for a point it does not list) and the simulated period."""
    kind = plant.technology(spec)
    grid = sites.loc[(spec.site, kind)] if (spec.site, kind) in sites.index else None
    return {
        "resource_id": spec.resource_id,
        "origin": origin,
        "technology": kind,
        "site": spec.site,
        "node": node,
        "latitude": spec.lat,
        "longitude": spec.lon,
        "grid_latitude": None if grid is None else float(grid["grid_latitude"]),
        "grid_longitude": None if grid is None else float(grid["grid_longitude"]),
        "grid_elevation_m": None if grid is None else float(grid["grid_elevation_m"]),
        "ac_mw": spec.ac_mw,
        "params_json": json.dumps(asdict(spec), sort_keys=True),
        "weather_endpoint": None if grid is None else str(grid["endpoint"]),
        "weather_model": None if grid is None else str(grid["model"]),
        "period_start_utc": generation.index.min() if len(generation) else pd.NaT,
        "period_end_utc": generation.index.max() if len(generation) else pd.NaT,
        "sim_version": plant.SIM_VERSION,
    }


def frames(
    specs: list[plant.SolarSpec | plant.WindSpec],
    series: list[pd.Series],
    *,
    origin: str,
    nodes: dict[str, str],
    sites: pd.DataFrame,
) -> tuple[pd.DataFrame, pd.DataFrame]:
    """(generation, registry) in registry column order from simulated series."""
    parts = []
    rows = []
    for spec, gen in zip(specs, series, strict=True):
        parts.append(
            pd.DataFrame(
                {
                    "resource_id": spec.resource_id,
                    "ts_utc": gen.index,
                    "potential_mw": gen.to_numpy(dtype=float),
                }
            )
        )
        rows.append(
            registry_row(spec, gen, origin=origin, node=nodes[spec.resource_id], sites=sites)
        )
    gen_columns = schemas.column_names("resource_generation")
    reg_columns = schemas.column_names("resource_registry")
    generation = (
        pd.concat(parts, ignore_index=True)[gen_columns]
        if parts
        else pd.DataFrame(columns=gen_columns)
    )
    generation = generation.sort_values(["resource_id", "ts_utc"]).reset_index(drop=True)
    registry = pd.DataFrame(rows, columns=reg_columns).sort_values("resource_id")
    for col in ("period_start_utc", "period_end_utc"):
        registry[col] = pd.to_datetime(registry[col], utc=True)
    return generation, registry.reset_index(drop=True)


def simulate_portfolio(ctx: BuildContext) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Simulate every portfolio resource over the full coverage of its site's committed
    weather. Returns (generation, registry) in registry column order, `origin = 'portfolio'`."""
    table = plant.portfolio_table(ctx)
    specs = [plant.spec_from_row(row) for _, row in table.iterrows()]
    nodes = dict(zip(table["resource_id"], table["node"].astype(str), strict=True))
    series = []
    for spec in specs:
        wx = plant.load_resource_weather(plant.technology(spec), spec.site, ctx)
        series.append(plant.simulate(spec, wx))
    return frames(specs, series, origin="portfolio", nodes=nodes, sites=read_sites(ctx))


def build(ctx: BuildContext) -> list[FactResult]:
    generation, registry = simulate_portfolio(ctx)
    return [
        write_parquet("resource_generation", generation, ctx),
        write_parquet("resource_registry", registry, ctx),
    ]
