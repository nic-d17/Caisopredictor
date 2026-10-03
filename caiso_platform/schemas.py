"""Schemas of the files the platform writes: the committed raw datasets under lake/raw/ and the
derived (gitignored) fact files that Python hands to dbt.

One registry, so a producer cannot drift from the staging model that reads its file. Changing a
schema here is a change to a dbt source: do both in the same commit.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import pyarrow as pa

# Real-time prices are provisional for five business days (tariff section 35). A row is final when
# its last fetch happened at least this many calendar days after the interval's UTC date: 14 covers
# five business days across a holiday cluster. Mirrors the dbt var `rt_final_after_days` (a test
# asserts the two agree).
RT_FINAL_AFTER_DAYS = 14


@dataclass(frozen=True)
class RawFile:
    """A committed, platform-owned raw CSV: its columns in file order, its key (also the sort
    order of the file) and its time column. `path` is relative to lake/raw/; `{node}` is
    substituted; a year-partitioned dataset names a directory holding one `<UTC year>.csv`."""

    path: str
    columns: tuple[str, ...]
    key: tuple[str, ...]
    time_column: str | None = None
    partition: str | None = None  # "year" | None


RAW: dict[str, RawFile] = {
    "fmm_lmp": RawFile(
        "fmm_lmp/{node}",
        ("ts_utc", "lmp", "mce", "mcc", "mcl", "mghg", "fetched_at_utc"),
        ("ts_utc",),
        "ts_utc",
        "year",
    ),
    # UTC days the file holds short after a retry (OASIS returned them short, or intervals were
    # quarantined); `missing` mode does not request them again, and a refetch that completes a
    # day removes its record.
    "fmm_known_gaps": RawFile(
        "fmm_lmp/known_gaps.csv",
        ("node", "utc_date", "n_intervals", "recorded_at_utc"),
        ("node", "utc_date"),
    ),
    "resource_wx_solar": RawFile(
        "resource_weather/solar.csv",
        (
            "valid_time_utc",
            "site",
            "shortwave_radiation",
            "direct_normal_irradiance",
            "diffuse_radiation",
            "temperature_2m",
            "wind_speed_10m",
        ),
        ("valid_time_utc", "site"),
        "valid_time_utc",
    ),
    "resource_wx_wind": RawFile(
        "resource_weather/wind.csv",
        (
            "valid_time_utc",
            "site",
            "wind_speed_80m",
            "wind_speed_10m",
            "temperature_2m",
            "surface_pressure",
        ),
        ("valid_time_utc", "site"),
        "valid_time_utc",
    ),
    # Grid cell and model behind each site's weather, as the API reports them (no fetch stamp, so a
    # refresh that finds nothing new leaves the file byte-identical).
    "resource_wx_sites": RawFile(
        "resource_weather/sites.csv",
        (
            "site",
            "kind",
            "endpoint",
            "model",
            "requested_latitude",
            "requested_longitude",
            "grid_latitude",
            "grid_longitude",
            "grid_elevation_m",
        ),
        ("site", "kind"),
    ),
}


def raw_path(name: str, lake_raw_dir: Path, node: str) -> Path:
    """Absolute path of a raw dataset (a file, or the directory of a year-partitioned one)."""
    return lake_raw_dir / RAW[name].path.format(node=node)


S = pa.string()
D = pa.date32()
T = pa.timestamp("us", tz="UTC")
I = pa.int32()  # noqa: E741 - one-letter type aliases keep the registry readable
F = pa.float64()
B = pa.bool_()

# table -> (path under derived_dir, ordered (column, type) pairs)
DERIVED: dict[str, tuple[str, list[tuple[str, pa.DataType]]]] = {
    "issued_forecasts": (
        "forecasts/issued_forecasts.parquet",
        [
            ("file_name", S),
            ("node", S),
            ("target_date", D),
            ("is_reissue_file", B),
            ("row_in_file", I),
            ("hour_seq", I),
            ("ts_utc", T),
            ("interval_start_pt", S),
            ("he_pt", I),
            ("p10", F),
            ("p50", F),
            ("p90", F),
            ("issued_at_utc", T),
            ("model_gen", S),
            ("n_rows_in_file", I),
            ("expected_hours", I),
        ],
    ),
    "scored_forecasts": (
        "forecasts/scored_forecasts.parquet",
        [
            ("score_table", S),
            ("target_date", D),
            ("node", S),
            ("model_gen", S),
            ("row_in_day", I),
            ("hour_seq", I),
            ("ts_utc", T),
            ("he_pt", I),
            ("p10", F),
            ("p50", F),
            ("p90", F),
            ("actual", F),
        ],
    ),
    "replay_forecasts": (
        "forecasts/replay_forecasts.parquet",
        [
            ("file_name", S),
            ("horizon_days", I),
            ("node", S),
            ("target_date", D),
            ("row_in_day", I),
            ("hour_seq", I),
            ("ts_utc", T),
            ("he_pt", I),
            ("p10", F),
            ("p50", F),
            ("p90", F),
            ("p50_before", F),
            ("actual", F),
            ("naive_recent", F),
            ("naive_weekly", F),
            ("in_sample", B),
            ("n_rows_in_day", I),
            ("expected_hours", I),
            ("is_complete_day", B),
        ],
    ),
    "virtual_bids": (
        "positions/virtual_bids.parquet",
        [
            ("strategy_id", S),
            ("forecast_source", S),
            ("node", S),
            ("target_date", D),
            ("ts_utc", T),
            ("side", S),
            ("bid_mw", F),
            ("limit_price_usd_mwh", F),
            ("info_cutoff_utc", T),
            ("forecast_issued_at_utc", T),
            ("info_max_da_ts_utc", T),
        ],
    ),
    "battery_dispatch": (
        "positions/battery_dispatch.parquet",
        [
            ("asset_id", S),
            ("strategy_id", S),
            ("forecast_source", S),
            ("node", S),
            ("target_date", D),
            ("ts_utc", T),
            ("hour_seq", I),
            ("decision_price_usd_mwh", F),
            ("charge_mw", F),
            ("discharge_mw", F),
            ("soc_mwh", F),
        ],
    ),
    "battery_dispatch_control": (
        "positions/battery_dispatch_control.parquet",
        [
            ("asset_id", S),
            ("strategy_id", S),
            ("forecast_source", S),
            ("target_date", D),
            ("n_hours", I),
            ("charge_mwh", F),
            ("discharge_mwh", F),
            ("settle_usd", F),
            ("power_mw", F),
            ("energy_mwh", F),
            ("rte", F),
            ("cycles_per_day", F),
            ("degradation_usd_mwh", F),
            ("soc0_frac", F),
        ],
    ),
    "resource_generation": (
        "resources/resource_generation.parquet",
        [("resource_id", S), ("ts_utc", T), ("potential_mw", F)],
    ),
    "resource_registry": (
        "resources/resource_registry.parquet",
        [
            ("resource_id", S),
            ("origin", S),
            ("technology", S),
            ("site", S),
            ("node", S),
            ("latitude", F),
            ("longitude", F),
            ("grid_latitude", F),
            ("grid_longitude", F),
            ("grid_elevation_m", F),
            ("ac_mw", F),
            ("params_json", S),
            ("weather_endpoint", S),
            ("weather_model", S),
            ("period_start_utc", T),
            ("period_end_utc", T),
            ("sim_version", S),
        ],
    ),
}


def arrow_schema(table: str) -> pa.Schema:
    return pa.schema(DERIVED[table][1])


def column_names(table: str) -> list[str]:
    return [name for name, _ in DERIVED[table][1]]
