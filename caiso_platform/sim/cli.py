"""python -m caiso_platform simulate: a hypothetical renewable resource, priced at the hub.

    simulate --type solar|wind --mw F (--site NAME | --lat F --lon F --name SLUG)
             [--start YYYY-MM-DD --end YYYY-MM-DD]   Pacific delivery dates, inclusive
             [--weather cached|fetch]                cached = the committed files (named sites)
             solar: [--mount hsat|fixed] [--tilt 25 --azimuth 180] [--dc-ac 1.3] [--losses 0.14]
             wind:  [--hub-height 80] [--rated-speed 11.5] [--losses 0.15]
             [--no-settle]                           physics only: yearly MWh and capacity factor

Python stops at megawatts. Without --no-settle the scenario is written under
lake/derived/adhoc/<resource_id>/ (registry origin `adhoc`, generation) and the warehouse's own
supply models are built into that directory's DuckDB file, so revenue and value factor come
from the same SQL as the portfolio. The main warehouse file is never opened, and an ad hoc
resource never enters the books (int_ledger__supply keeps portfolio resources only).
"""

from __future__ import annotations

import argparse
import dataclasses
import sys
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pandas as pd

from caiso_platform import schemas
from caiso_platform.build import dbt_build
from caiso_platform.facts import generation
from caiso_platform.ingest import resource_weather
from caiso_platform.io import write_parquet
from caiso_platform.paths import BuildContext, default_context
from caiso_platform.seeds import read_seed
from caiso_platform.sim import plant
from caiso_platform.timeutil import MARKET_TZ, pt_day_hours_utc

LIMITATIONS = (
    "Limits: priced at the SP15 trading hub, not a plant node; day-ahead energy only (no "
    "imbalance, ancillary services, RA, RECs, PPA or tax credits); simulated generation from one "
    "weather grid point with perfect-foresight curtailment against the cleared DA price; wind is "
    "materially less certain than solar. Full years only are comparable; partial years are "
    "flagged."
)

SELECT = ["+rpt_supply_resource_yearly", "+rpt_supply_shape_validation"]
EXCLUDE = ["tag:portfolio_only"]


class UsageError(Exception):
    pass


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="python -m caiso_platform simulate",
        description="Simulate a hypothetical solar or wind resource and settle it at the hub.",
    )
    p.add_argument("--type", required=True, choices=["solar", "wind"], dest="kind")
    p.add_argument("--mw", required=True, type=float, help="AC rating, MW")
    where = p.add_mutually_exclusive_group(required=True)
    where.add_argument("--site", help="a weather_sites seed site with committed weather")
    where.add_argument(
        "--lat", type=float, help="latitude of an arbitrary point (needs --lon, --name)"
    )
    p.add_argument("--lon", type=float)
    p.add_argument("--name", help="slug naming the arbitrary point")
    p.add_argument("--start", type=date.fromisoformat, help="first Pacific delivery date")
    p.add_argument("--end", type=date.fromisoformat, help="last Pacific delivery date")
    p.add_argument(
        "--weather",
        choices=["cached", "fetch"],
        default="cached",
        help="cached: the committed files (default); fetch: one Open-Meteo pull per calendar "
        "year, cached under lake/derived/wx_cache/",
    )
    solar = p.add_argument_group("solar")
    solar.add_argument("--mount", choices=["hsat", "fixed"], default="hsat")
    solar.add_argument("--tilt", type=float, default=25.0, help="fixed mount tilt, degrees")
    solar.add_argument("--azimuth", type=float, default=180.0, help="fixed mount azimuth, N=0 E=90")
    solar.add_argument("--dc-ac", type=float, default=1.3, dest="dc_ac")
    wind = p.add_argument_group("wind")
    wind.add_argument("--hub-height", type=float, default=80.0, dest="hub_height")
    wind.add_argument("--rated-speed", type=float, default=11.5, dest="rated_speed")
    p.add_argument("--losses", type=float, default=None, help="0.14 solar, 0.15 wind")
    p.add_argument("--no-settle", action="store_true", dest="no_settle")
    return p


def _slug(text: str) -> str:
    return "".join(c if c.isalnum() else "_" for c in text.strip().lower()).strip("_")


def make_spec(a: argparse.Namespace, site: str, lat: float, lon: float):
    mw = f"{a.mw:g}"
    if a.kind == "solar":
        suffix = "" if a.mount == "hsat" else f"_{a.mount}"
        return plant.SolarSpec(
            resource_id=f"solar_{site}_{mw}mw{suffix}",
            site=site,
            lat=lat,
            lon=lon,
            ac_mw=a.mw,
            mount=a.mount,
            tilt_deg=a.tilt,
            azimuth_deg=a.azimuth,
            dc_ac_ratio=a.dc_ac,
            loss_fraction=0.14 if a.losses is None else a.losses,
        )
    return plant.WindSpec(
        resource_id=f"wind_{site}_{mw}mw",
        site=site,
        lat=lat,
        lon=lon,
        ac_mw=a.mw,
        hub_height_m=a.hub_height,
        rated_speed_ms=a.rated_speed,
        loss_fraction=0.15 if a.losses is None else a.losses,
    )


def _fetch_window(a: argparse.Namespace) -> tuple[date, date]:
    """UTC dates [start, end) to fetch for the requested delivery window, with a day of margin
    on each side for the hour-label shift and the Pacific offset; the committed history's own
    range by default."""
    start = date(2023, 4, 1) if a.start is None else a.start - timedelta(days=1)
    today = datetime.now(UTC).date()
    end = today - timedelta(days=1) if a.end is None else min(a.end + timedelta(days=2), today)
    return start, end


def fetched_weather(
    a: argparse.Namespace, site: str, lat: float, lon: float, ctx: BuildContext
) -> tuple[pd.DataFrame, dict]:
    """One Open-Meteo pull for the point (per calendar year), cached as a long CSV under
    lake/derived/wx_cache/ keyed by kind, point and window; returns the weather frame and the
    site's provenance row (endpoint, model, grid cell)."""
    start, end = _fetch_window(a)
    cache = ctx.derived_dir / "wx_cache"
    cache.mkdir(parents=True, exist_ok=True)
    stem = f"{a.kind}_{site}_{lat:.4f}_{lon:.4f}_{start}_{end}"
    weather_path, meta_path = cache / f"{stem}.csv", cache / f"{stem}.sites.csv"
    if not (weather_path.exists() and meta_path.exists()):
        print(f"[simulate] fetching {a.kind} weather for {site} ({lat}, {lon}) {start}..{end}")
        frame = resource_weather.fetch_site_window(a.kind, site, lat, lon, start, end)
        meta = pd.DataFrame([resource_weather.probe_site(a.kind, site, lat, lon)])
        frame.to_csv(weather_path, index=False)
        meta.to_csv(meta_path, index=False)
    long = pd.read_csv(weather_path, dtype={"site": str})
    meta = pd.read_csv(meta_path).iloc[0].to_dict()
    return plant.weather_frame(long, site), meta


def resolve(a: argparse.Namespace, ctx: BuildContext):
    """The spec, its weather frame and the provenance frame for the registry."""
    if a.site is not None:
        site = a.site
        sites = read_seed("weather_sites", ctx).set_index("site")
        if site not in sites.index:
            raise UsageError(f"unknown site {site!r}; weather_sites has {sorted(sites.index)}")
        lat, lon = float(sites.at[site, "latitude"]), float(sites.at[site, "longitude"])
    else:
        if a.lon is None or not a.name:
            raise UsageError("--lat needs --lon and --name")
        site, lat, lon = _slug(a.name), a.lat, a.lon
        if a.weather == "cached":
            raise UsageError(
                f"no cached weather exists for an arbitrary point ({lat}, {lon}); the committed "
                "files cover the portfolio sites only. Use --weather fetch (one Open-Meteo pull "
                "per calendar year, cached under lake/derived/wx_cache/) or --site."
            )
    spec = make_spec(a, site, lat, lon)
    if a.weather == "fetch":
        wx, meta = fetched_weather(a, site, lat, lon, ctx)
        provenance = pd.DataFrame([meta]).set_index(["site", "kind"])
    else:
        try:
            wx = plant.load_resource_weather(a.kind, site, ctx)
        except (FileNotFoundError, ValueError) as e:
            raise UsageError(f"{e}; pass --weather fetch to pull it from Open-Meteo") from e
        provenance = generation.read_sites(ctx)
    return spec, wx, provenance


def window(gen: pd.Series, start: date | None, end: date | None) -> pd.Series:
    """Hours of the Pacific delivery dates [start, end], inclusive; open ends stay open."""
    if start is not None:
        gen = gen[gen.index >= pt_day_hours_utc(start)[0]]
    if end is not None:
        gen = gen[gen.index <= pt_day_hours_utc(end)[-1]]
    return gen


def yearly_physics(gen: pd.Series, ac_mw: float) -> pd.DataFrame:
    """Per Pacific calendar year: hours, potential MWh and capacity factor, from Python alone."""
    years = gen.index.tz_convert(MARKET_TZ).year
    rows = []
    for year, part in gen.groupby(years):
        hours_in_year = len(
            pd.date_range(
                pd.Timestamp(f"{year}-01-01", tz=MARKET_TZ),
                pd.Timestamp(f"{year + 1}-01-01", tz=MARKET_TZ),
                freq="h",
                inclusive="left",
            )
        )
        rows.append(
            {
                "year": int(year),
                "n_hours": len(part),
                "coverage": len(part) / hours_in_year,
                "is_full_year": len(part) / hours_in_year >= 0.98,
                "potential_mwh": float(part.sum()),
                "capacity_factor": float(part.sum() / (ac_mw * len(part))),
            }
        )
    return pd.DataFrame(rows)


def _print_frame(frame: pd.DataFrame, formats: dict[str, str]) -> None:
    out = frame.copy()
    for col, fmt in formats.items():
        if col in out.columns:
            out[col] = out[col].map(lambda v, fmt=fmt: "" if pd.isna(v) else format(v, fmt))
    print(out.to_string(index=False))


YEARLY_COLUMNS = [
    "strategy_id", "year", "is_full_year", "n_hours", "capacity_factor", "flat_price_usd_mwh",
    "capture_price_usd_mwh", "value_factor", "value_factor_realized",
    "capture_price_delivered_usd_mwh", "curtailed_share", "share_energy_in_negative_price_hours",
    "revenue_usd", "revenue_per_mw_year",
]  # fmt: skip
YEARLY_FORMATS = {
    "capacity_factor": ".3f", "flat_price_usd_mwh": ".2f", "capture_price_usd_mwh": ".2f",
    "value_factor": ".3f", "value_factor_realized": ".3f", "capture_price_delivered_usd_mwh": ".2f",
    "curtailed_share": ".3f", "share_energy_in_negative_price_hours": ".3f",
    "revenue_usd": ",.0f", "revenue_per_mw_year": ",.0f",
}  # fmt: skip
VALIDATION_FORMATS = {
    "corr_with_fleet_forecast": ".3f", "corr_daylight_hours": ".3f", "corr_daily_energy": ".3f",
    "resource_value_factor": ".3f", "fleet_value_factor": ".3f",
}  # fmt: skip


def settle(spec, gen: pd.Series, provenance: pd.DataFrame, ctx: BuildContext) -> int:
    """Land the scenario under lake/derived/adhoc/<resource_id>/ and build the supply reports
    into that directory's own DuckDB file with the warehouse's SQL."""
    adhoc_dir = ctx.derived_dir / "adhoc" / spec.resource_id
    adhoc = dataclasses.replace(ctx, derived_dir=adhoc_dir, duckdb_path=adhoc_dir / "adhoc.duckdb")
    frames = generation.frames(
        [spec], [gen], origin="adhoc", nodes={spec.resource_id: ctx.node}, sites=provenance
    )
    for table, frame in zip(("resource_generation", "resource_registry"), frames, strict=True):
        write_parquet(table, frame, adhoc)
    rc = dbt_build(
        adhoc,
        select=SELECT,
        exclude=EXCLUDE,
        # cautious: dbt's default also runs every test that references a selected model from one
        # outside the selection (complete_operating_days on the prices joins dim_date, which is
        # not an ancestor here); the target path keeps the main build's target/ untouched.
        extra_args=["--indirect-selection", "cautious", "--target-path", str(adhoc_dir / "target")],
    )
    if rc:
        return rc
    import duckdb

    con = duckdb.connect(str(adhoc.duckdb_path), read_only=True)
    try:
        con.execute("set TimeZone = 'UTC'")
        yearly = con.execute(
            "select * from marts.rpt_supply_resource_yearly where resource_id = ? "
            "order by strategy_id, year",
            [spec.resource_id],
        ).df()
        validation = con.execute(
            "select * from marts.rpt_supply_shape_validation where resource_id = ? order by year",
            [spec.resource_id],
        ).df()
    finally:
        con.close()
    print(f"\n{spec.resource_id}: settled at {ctx.node} under each supply strategy's offer floor")
    print(f"(rpt_supply_resource_yearly in {adhoc.duckdb_path})")
    if yearly.empty:
        print("no hour of the simulated window has a day-ahead price: nothing to settle")
    else:
        _print_frame(yearly[YEARLY_COLUMNS], YEARLY_FORMATS)
    print("\nshape validation against the SP15 fleet forecast, full years only")
    if validation.empty:
        print("no full year in the window")
    else:
        _print_frame(validation.drop(columns=["resource_id", "technology"]), VALIDATION_FORMATS)
    print(f"\n{LIMITATIONS}")
    return 0


def main(argv: list[str]) -> int:
    a = build_parser().parse_args(argv)
    ctx = default_context()
    try:
        spec, wx, provenance = resolve(a, ctx)
        gen = window(plant.simulate(spec, wx), a.start, a.end)
    except (UsageError, ValueError) as e:
        print(f"simulate: {e}", file=sys.stderr)
        return 2
    if gen.empty:
        print("simulate: no simulated hour in the requested window", file=sys.stderr)
        return 2
    print(
        f"{spec.resource_id}: {len(gen):,} hours "
        f"{gen.index.min():%Y-%m-%d %H:%M}Z..{gen.index.max():%Y-%m-%d %H:%M}Z, "
        f"{dataclasses.asdict(spec)}"
    )
    if a.no_settle:
        _print_frame(
            yearly_physics(gen, spec.ac_mw),
            {"coverage": ".3f", "potential_mwh": ",.0f", "capacity_factor": ".3f"},
        )
        return 0
    return settle(spec, gen, provenance, ctx)


def registry_path(ctx: BuildContext, resource_id: str) -> Path:
    """Where an ad hoc run's registry lands (for tests and callers)."""
    return ctx.derived_dir / "adhoc" / resource_id / schemas.DERIVED["resource_registry"][0]
