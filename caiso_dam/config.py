"""Configuration: the default node, the weather sites and variables, the source URLs and request
pacing, the weather-vintage boundaries and the feature lists of the near and far model bundles.
Plain values and one helper, `_all_sites`, with no I/O; a module that needs a setting imports it
from here, so each setting has one definition."""

from __future__ import annotations

from datetime import date


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

LA_TZ = "America/Los_Angeles"

# Trading hubs: TH_SP15_GEN-APND, TH_NP15_GEN-APND, TH_ZP26_GEN-APND.
# DLAPs also work, e.g. DLAP_SCE-APND, DLAP_PGAE-APND, DLAP_SDGE-APND.
DEFAULT_NODE = "TH_SP15_GEN-APND"

# (name, lat, lon, load weight). Rough weighting of CAISO demand centers.
LOAD_CITIES = [
    ("los_angeles", 34.05, -118.24, 0.34),
    ("san_diego", 32.72, -117.16, 0.14),
    ("san_jose", 37.34, -121.89, 0.20),
    ("sacramento", 38.58, -121.49, 0.16),
    ("fresno", 36.74, -119.79, 0.16),
]

# Major wind resource areas (10m wind speed used for train/predict consistency).
WIND_SITES = [
    ("tehachapi", 35.10, -118.30),
    ("altamont", 37.73, -121.65),
    ("san_gorgonio", 33.92, -116.55),
]

# Major utility-scale solar regions.
SOLAR_SITES = [
    ("mojave", 35.05, -118.15),
    ("desert_center", 33.71, -115.40),
    ("westlands", 36.30, -120.20),
]

HOURLY_VARS = [
    "temperature_2m",
    "relative_humidity_2m",
    "shortwave_radiation",
    "wind_speed_10m",
    "cloud_cover",
]

# Fuel regions whose Gas Price Index maps to the SoCal Citygate hub with
# Balancing Authority = CISO, per CAISO's fuelregion_electricregiondefinitions.xlsx
# (sheet "Fuel Region"). Non-GHG variants (Cap & Trade Credit = N): the carbon
# cost is carried separately by the GHG allowance feature, so the GHG-inclusive
# regions would double-count it. SP15 spans SCE + SDG&E territory.
GAS_FUEL_REGIONS = ["FRSCE1", "FRSDG1"]

OASIS_URL = "https://oasis.caiso.com/oasisapi/SingleZip"
OASIS_CHUNK_DAYS = 25          # PRC_LMP requests are capped at 31 days
OASIS_SLEEP_SECONDS = 5        # OASIS asks for at most one request every 5 s
ARCHIVE_LAG_DAYS = 7           # ERA5 archive trails realtime by ~5 days
HISTFCST_LAG_DAYS = 2          # Historical Forecast archive trails ~2 days

# Forecast-vintage weather (Previous Runs API). Full 35-variable archive floor
# probed at ~2024-01-25; Feb 2024 is the clean start. The seam hour is the
# PROVISIONAL issue-availability boundary: previous_dayN implies an init ~24N h
# before each valid time, and we treat inits up to 16:00 UTC (~09:00 PDT) on
# the issue day as available. Runs publish ~3-5h after init, so this is
# optimistic near the boundary - validated/adjusted via data/wx_snapshots
# comparisons (see HORIZON_AUDIT.md).
PREVRUN_START = date(2024, 2, 1)
PREVRUN_VARS = [f"{v}_previous_day{d}" for v in HOURLY_VARS for d in range(1, 8)]
SEAM_UTC_HOUR = 16

WEATHER_FEATURES = [
    "temp", "rh", "cloud", "cdd", "hdd",
    "rad_city", "rad_solar", "wind", "wind_pw",
    "tmax_day", "tmax_prev", "temp_lag24",
]
CALENDAR_FEATURES = [
    "hour", "dow", "month", "is_weekend", "is_holiday",
    "day_before_holiday", "day_after_holiday", "observed_holiday",
    "hour_sin", "hour_cos", "doy_sin", "doy_cos",
]
# Price lag/regime features anchor the model to the current price level so a
# structural shift (e.g. solar-duck deepening) doesn't leave weather-only
# predictions stranded in an old regime. vol_7d tracks recent spikiness and
# cong_share_7d how much of the LMP has been congestion, both lagged 24h.
LAG_FEATURES = ["lag_1d", "lag_7d", "roll7_mean", "neg_share_30d", "vol_7d", "cong_share_7d"]

# Strictly prior-day fuel and carbon prices (gas sets the marginal thermal
# cost; the GHG allowance price is the carbon adder on top of it).
FUEL_FEATURES = ["gas_lag1", "ghg_lag1"]

# CAISO's own day-ahead quantities. Vintages chosen for publication strictly
# before the 10:00 PT D-1 bid deadline, identical in training and predict:
#   load:  SLD_FCST market_run_id=2DA (published on D-2; the DAM-vintage load
#          forecast lands ~09:15 on D-1, too tight to rely on)
#   solar/wind: SLD_REN_FCST market_run_id=DAM - the only forecast vintage
#          OASIS carries; it is the *input* forecast to the DAM run, published
#          ~05:30-06:00 PT on D-1, before the bid deadline.
ISO_FEATURES = ["load_fc", "solar_fc", "wind_fc", "net_load_fc"]

# Generator outages from CAISO's daily Curtailed and Non-Operational
# Generators AM report (published ~08:30 PT, before the 10:00 issue, so the
# issue day's own report is legal; a missing morning report falls back to the
# prior available day via as-of alignment in build_outage_features).
# outage_anom_30d is the deviation of the FORCED series from its trailing
# 30-day mean - the planned component dominates maintenance seasonality.
OUTAGE_FEATURES = ["outage_mw", "outage_forced_mw", "outage_anom_30d"]

FEATURES = (WEATHER_FEATURES + CALENDAR_FEATURES + LAG_FEATURES + FUEL_FEATURES
            + ISO_FEATURES + OUTAGE_FEATURES)

# Far-horizon feature set (D+2 and beyond): issue-relative price features.
# For a target day T issued at horizon k, the last published delivery day is
# the issue day I = T-k (DAM prices for day X publish ~13:00 PT on X-1), so
# lag_recent reads the same PT hour on I and the regime windows end at I.
# horizon_days lets one model serve k = 2..7 (k=2 is reachable at predict via
# the near-source fallback and scored by the backtest, so it must be in the
# trained support); training samples each historical day at every horizon.
ISSUE_PRICE_FEATURES = ["lag_recent", "roll7_iss", "neg_share_30d_iss"]
FAR_FEATURES = (WEATHER_FEATURES + CALENDAR_FEATURES + ISSUE_PRICE_FEATURES
                + ["horizon_days"] + OUTAGE_FEATURES)
FAR_TRAIN_HORIZONS = range(2, 8)


OUTAGE_URL = "https://www.caiso.com/documents/curtailed-non-operational-generator-am-report-{slug}.xlsx"


def _all_sites() -> list[tuple[str, float, float]]:
    return [(n, la, lo) for n, la, lo, _ in LOAD_CITIES] + WIND_SITES + SOLAR_SITES
