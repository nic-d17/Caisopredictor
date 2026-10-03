"""The source registry: every dataset the platform ingests or audits, in one table.

Two kinds of source. Platform sources live under lake/raw/ and have exactly one write path,
`ingest_one`. External sources are the nine caches the forecast loop writes under data/ on the
issue path; the platform audits them with `check_one` and never writes them, so the loop stays
the only writer of its own state store. A fetcher is named by dotted path and imported at call
time, so this module imports nothing but the standard library and the schema registry.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date

from caiso_platform import schemas


@dataclass(frozen=True)
class SourceSpec:
    name: str
    # "window": idempotent windowed upsert; "snapshot": whole-table replace; "external": written
    # by the forecast loop under data/, audited and never fetched here.
    mode: str
    host: str  # "oasis" | "open_meteo" | "caiso_web"
    # Platform sources: schemas.RAW[name].path under lake_raw_dir; external sources: the file
    # name under data_dir. `{node}` is substituted from the build context.
    path: str
    time_column: str | None
    key: tuple[str, ...]
    step: str | None  # "15min" | "1h" | "1D" | "pt_day"; None for a snapshot
    required: bool  # the scheduled refresh fails on a required source (fmm_lmp only)
    chunk_days: int | None
    default_start: date | None
    end_offset_days: int  # default request end (exclusive) = current UTC date + this
    freshness_warn_hours: int | None  # `warn:` only; None when nothing refreshes the file
    fetcher: str | None  # "module:function", imported at call time; None for an external source
    # The header `check_one` requires. None for the wide weather caches, whose column set is the
    # forecaster's: only their time column is checked.
    columns: tuple[str, ...] | None = None
    # Columns whose values decide `rows_changed` on a refetch: the fetch stamp moves on every
    # refetch and is not a change.
    value_columns: tuple[str, ...] = ()

    @property
    def group_columns(self) -> tuple[str, ...]:
        """Key columns other than the time column: the groups a time grid is checked per."""
        return tuple(c for c in self.key if c != self.time_column)

    @property
    def partition(self) -> str | None:
        return schemas.RAW[self.name].partition if self.name in schemas.RAW else None


def _platform(name: str, **kw) -> SourceSpec:
    raw = schemas.RAW[name]
    values = tuple(c for c in raw.columns if c not in raw.key and c != "fetched_at_utc")
    return SourceSpec(
        name=name,
        path=raw.path,
        time_column=raw.time_column,
        key=raw.key,
        columns=raw.columns,
        value_columns=values,
        **kw,
    )


def _external(name: str, host: str, path: str, step: str, columns, warn_hours) -> SourceSpec:
    return SourceSpec(
        name=name,
        mode="external",
        host=host,
        path=path,
        time_column="ts_utc",
        key=("ts_utc",),
        step=step,
        required=False,
        chunk_days=None,
        default_start=None,
        end_offset_days=0,
        freshness_warn_hours=warn_hours,
        fetcher=None,
        columns=columns,
    )


_PLATFORM = [
    # FMM prices. The current UTC day is requested too (end offset +1): OASIS returns the intervals
    # published so far, so the 21:30 UTC refresh settles the whole of Pacific day D-1, and
    # completeness is judged on complete UTC days only. OASIS retains about 39 months, so
    # default_start is the oldest day inside the window when the history was first fetched.
    _platform(
        "fmm_lmp",
        mode="window",
        host="oasis",
        step="15min",
        required=True,
        chunk_days=25,
        default_start=date(2023, 8, 1),
        end_offset_days=1,
        freshness_warn_hours=36,
        fetcher="caiso_platform.ingest.fmm:fetch_window",
    ),
    # Open-Meteo archives trail real time: the request ends stop short of today so a window never
    # asks for a day the archive has not produced. Refreshed by hand, so the freshness bar is loose.
    _platform(
        "resource_wx_solar",
        mode="window",
        host="open_meteo",
        step="1h",
        required=False,
        chunk_days=365,
        default_start=date(2023, 4, 1),
        end_offset_days=-2,
        freshness_warn_hours=14 * 24,
        fetcher="caiso_platform.ingest.resource_weather:fetch_solar_window",
    ),
    _platform(
        "resource_wx_wind",
        mode="window",
        host="open_meteo",
        step="1h",
        required=False,
        chunk_days=365,
        default_start=date(2023, 4, 1),
        end_offset_days=-1,
        freshness_warn_hours=14 * 24,
        fetcher="caiso_platform.ingest.resource_weather:fetch_wind_window",
    ),
    _platform(
        "resource_wx_sites",
        mode="snapshot",
        host="open_meteo",
        step=None,
        required=False,
        chunk_days=None,
        default_start=None,
        end_offset_days=0,
        freshness_warn_hours=None,
        fetcher="caiso_platform.ingest.resource_weather:fetch_sites",
    ),
]

# (name, host, file under data/, step, header or None, freshness bar in hours or None).
# The forecast loop appends to the OASIS caches every morning for the issue day, so a lag of two
# days is normal and the bar is three. GHG is one row per Pacific business day stamped at Pacific
# midnight. Outages is one row per report date labelled as UTC midnight; a day whose report
# failed is never retried by the loop. The two archive weather caches are advanced only by an
# explicit `fetch`, never by the daily loop, so they carry no freshness bar.
_OUTAGE_COLUMNS = ("ts_utc", "outage_mw", "outage_forced_mw")
_EXTERNAL = [
    ("lmp_dam", "oasis", "lmp_{node}.csv", "1h", ("ts_utc", "lmp", "mcc"), 72),
    ("gas", "oasis", "gas_socal_citygate.csv", "1h", ("ts_utc", "gas"), 72),
    ("ghg", "oasis", "ghg_allowance.csv", "pt_day", ("ts_utc", "ghg"), 5 * 24),
    ("load_fc", "oasis", "load_fc_2da.csv", "1h", ("ts_utc", "load_fc"), 72),
    ("ren_fc", "oasis", "ren_fc_dam_SP15.csv", "1h", ("ts_utc", "solar_fc", "wind_fc"), 72),
    ("outages", "caiso_web", "outages_daily.csv", "1D", _OUTAGE_COLUMNS, 72),
    ("weather_prevrun", "open_meteo", "weather_prevrun.csv", "1h", None, 72),
    ("weather_history", "open_meteo", "weather_history.csv", "1h", None, None),
    ("weather_histfcst", "open_meteo", "weather_histfcst.csv", "1h", None, None),
]  # fmt: skip

SOURCES: dict[str, SourceSpec] = {s.name: s for s in _PLATFORM}
SOURCES.update({row[0]: _external(*row) for row in _EXTERNAL})

PLATFORM_SOURCES: tuple[str, ...] = (
    "fmm_lmp",
    "resource_wx_solar",
    "resource_wx_wind",
    "resource_wx_sites",
)
EXTERNAL_SOURCES: tuple[str, ...] = (
    "lmp_dam",
    "gas",
    "ghg",
    "load_fc",
    "ren_fc",
    "outages",
    "weather_prevrun",
    "weather_history",
    "weather_histfcst",
)


def get(name: str) -> SourceSpec:
    """The spec of a registered source; an unknown name lists the known ones."""
    try:
        return SOURCES[name]
    except KeyError:
        raise ValueError(f"unknown source {name!r}; known sources: {sorted(SOURCES)}") from None
