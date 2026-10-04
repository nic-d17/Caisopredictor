"""Feature builders shared by training, prediction, the backtest and the self-test: weather and
calendar features, the near price lags and the issue-relative price features, fuel and carbon,
CAISO's own forecasts, outages, and the horizon-sampled far training set. Pure functions of their
inputs; the holiday calendar is imported when `build_features` runs, not at import."""

from __future__ import annotations

from datetime import timedelta

import numpy as np
import pandas as pd

from caiso_dam.config import LA_TZ, LOAD_CITIES, WIND_SITES, SOLAR_SITES


# ---------------------------------------------------------------------------
# Feature engineering (shared by train and predict)
# ---------------------------------------------------------------------------

def build_outage_features(outages: pd.DataFrame, index: pd.DatetimeIndex,
                          horizon_days: int) -> pd.DataFrame:
    """As-of-issue outage state for each target row.

    The AM report of issue day I = T - horizon_days publishes ~08:30 PT,
    before the 10:00 issue, so I's own report is legal. If I's report is
    missing, the prior available day's values stand in (forward-fill), capped
    at 3 days of staleness — beyond that the features go NaN and the caller's
    fallback/refusal logic applies.
    outage_anom_30d = forced - trailing-30-day mean of forced, both as of I.
    """
    daily = outages.copy()
    daily.index = pd.Index(daily.index.date)
    la_date = pd.Series(index.tz_convert(LA_TZ).date, index=index)
    issue = la_date - timedelta(days=horizon_days)
    end = max(max(daily.index), issue.max())
    full = pd.Index(pd.date_range(min(daily.index), end, freq="D").date)
    filled = daily.reindex(full).ffill(limit=3)
    roll30 = filled["outage_forced_mw"].rolling(30, min_periods=15).mean()
    F = pd.DataFrame(index=index)
    F["outage_mw"] = issue.map(pd.Series(filled["outage_mw"].to_numpy(), index=full))
    F["outage_forced_mw"] = issue.map(pd.Series(filled["outage_forced_mw"].to_numpy(), index=full))
    F["outage_anom_30d"] = issue.map(
        pd.Series((filled["outage_forced_mw"] - roll30).to_numpy(), index=full))
    return F


def build_features(wx: pd.DataFrame) -> pd.DataFrame:
    """Turn the wide per-site weather frame into model features (UTC hourly index)."""
    import holidays as _holidays

    X = pd.DataFrame(index=wx.index)
    wsum = sum(w for *_, w in LOAD_CITIES)

    def city_wavg(var: str) -> pd.Series:
        return sum(wx[f"{var}__{n}"] * w for n, _, _, w in LOAD_CITIES) / wsum

    temp = city_wavg("temperature_2m")
    X["temp"] = temp
    X["rh"] = city_wavg("relative_humidity_2m")
    X["cloud"] = city_wavg("cloud_cover")
    X["rad_city"] = city_wavg("shortwave_radiation")

    # Degree measures around comfort band (deg C)
    X["cdd"] = (temp - 18.0).clip(lower=0.0)
    X["hdd"] = (15.0 - temp).clip(lower=0.0)

    # Renewable supply proxies
    X["rad_solar"] = wx[[f"shortwave_radiation__{n}" for n, _, _ in SOLAR_SITES]].mean(axis=1)
    ws = wx[[f"wind_speed_10m__{n}" for n, _, _ in WIND_SITES]].mean(axis=1)
    X["wind"] = ws
    X["wind_pw"] = (ws.clip(0.0, 15.0) / 15.0) ** 3  # crude turbine power curve

    # Heat persistence: today's and yesterday's daily max temp (LA calendar days)
    la_idx = X.index.tz_convert(LA_TZ)
    la_date = pd.Series(la_idx.date, index=X.index)
    X["tmax_day"] = temp.groupby(la_date).transform("max")
    daily_max = temp.groupby(la_date).max()
    prev_map = daily_max.shift(1)
    X["tmax_prev"] = la_date.map(prev_map)
    X["temp_lag24"] = temp.shift(24)

    # Calendar
    X["hour"] = la_idx.hour
    X["dow"] = la_idx.dayofweek
    X["month"] = la_idx.month
    X["is_weekend"] = (X["dow"] >= 5).astype(int)
    years = range(la_idx.min().year, la_idx.max().year + 1)
    hols = _holidays.country_holidays("US", subdiv="CA", years=years)
    X["is_holiday"] = la_date.map(lambda d: int(d in hols))
    # Adjacency: bridge days behave holiday-ish; observed celebrations (e.g.
    # July 3rd when the 4th is a Saturday) shift load without being the date.
    X["day_before_holiday"] = la_date.map(lambda d: int((d + timedelta(days=1)) in hols))
    X["day_after_holiday"] = la_date.map(lambda d: int((d - timedelta(days=1)) in hols))
    X["observed_holiday"] = la_date.map(
        lambda d: int("observed" in str(hols.get(d, "")).lower())
    )

    X["hour_sin"] = np.sin(2 * np.pi * X["hour"] / 24.0)
    X["hour_cos"] = np.cos(2 * np.pi * X["hour"] / 24.0)
    doy = la_idx.dayofyear
    X["doy_sin"] = np.sin(2 * np.pi * doy / 365.25)
    X["doy_cos"] = np.cos(2 * np.pi * doy / 365.25)
    return X


def build_lag_features(lmp: pd.Series | pd.DataFrame, index: pd.DatetimeIndex) -> pd.DataFrame:
    """Price lag/regime features on an hourly UTC index, shared by train and predict.

    All shifts are absolute-hour moves on the UTC index, so DST never skews them.
    Everything is lagged >= 24 h: for a target date D bid day-ahead, lag_1d uses
    D-1 and lag_7d uses D-7, both published before the DAM bid deadline, and the
    rolling stats end no later than hour t of D-1.

    Accepts the lmp cache frame (lmp + mcc columns) or a bare price Series
    (cong_share_7d is NaN without the congestion component).
    """
    if isinstance(lmp, pd.DataFrame):
        s = lmp["lmp"].sort_index()
        mcc = lmp["mcc"].sort_index() if "mcc" in lmp.columns else None
    else:
        s, mcc = lmp.sort_index(), None
    L = pd.DataFrame(index=index)
    L["lag_1d"] = s.shift(freq="24h").reindex(index)
    L["lag_7d"] = s.shift(freq="168h").reindex(index)
    # Trailing stats over full windows only (min_periods = window hours), then
    # shifted 24 h so the value at t summarizes (t-24h-window, t-24h].
    roll7 = s.rolling("7D", min_periods=168).mean()
    L["roll7_mean"] = roll7.shift(freq="24h").reindex(index)
    neg = s.lt(0.0).astype(float).mask(s.isna())  # NaN prices stay NaN, not "not negative"
    neg30 = neg.rolling("30D", min_periods=720).mean()
    L["neg_share_30d"] = neg30.shift(freq="24h").reindex(index)
    L["vol_7d"] = s.rolling("7D", min_periods=168).std().shift(freq="24h").reindex(index)
    if mcc is not None:
        # Ratio of rolling means (not mean of ratios): per-hour |MCC|/|LMP|
        # explodes when the LMP crosses zero.
        num = mcc.abs().rolling("7D", min_periods=168).mean()
        den = s.abs().rolling("7D", min_periods=168).mean().clip(lower=1.0)
        L["cong_share_7d"] = (num / den).shift(freq="24h").reindex(index)
    else:
        L["cong_share_7d"] = np.nan
    return L


def build_issue_lag_features(
    lmp: pd.Series | pd.DataFrame, index: pd.DatetimeIndex, horizon_days: int
) -> pd.DataFrame:
    """Issue-relative price features for far horizons.

    For a target row on PT delivery day T, the issue day is I = T - horizon_days
    and every value reads deliveries <= I only (published by the morning of I):
    lag_recent is the same PT-hour price on I - the freshest published delivery
    at issue - and the regime windows cover the 7 / 30 delivery days ending at
    I. Availability is bounded analytically by the lookup keys (day <= I), so
    the builder is horizon-safe on full history in training; predict still
    truncates and asserts as a tripwire.
    """
    s = (lmp["lmp"] if isinstance(lmp, pd.DataFrame) else lmp).sort_index()
    pt = s.index.tz_convert(LA_TZ)
    pt_date = pd.Index(pt.date)
    by_day_hour = dict(zip(zip(pt_date, pt.hour), s.to_numpy()))  # last wins on DST dupes

    daily_mean = s.groupby(pt_date).mean()
    daily_neg = s.lt(0.0).astype(float).mask(s.isna()).groupby(pt_date).mean()
    roll7 = daily_mean.rolling(7, min_periods=7).mean()
    neg30 = daily_neg.rolling(30, min_periods=30).mean()

    tgt_pt = index.tz_convert(LA_TZ)
    issue_day = [d - timedelta(days=horizon_days) for d in tgt_pt.date]
    F = pd.DataFrame(index=index)
    F["lag_recent"] = [by_day_hour.get((d, h), np.nan) for d, h in zip(issue_day, tgt_pt.hour)]
    F["roll7_iss"] = pd.Series(issue_day, index=index).map(roll7)
    F["neg_share_30d_iss"] = pd.Series(issue_day, index=index).map(neg30)
    F["horizon_days"] = horizon_days
    return F


def build_far_dataset(far_wx_by_k: dict[int, pd.DataFrame], lmp: pd.DataFrame,
                      outages: pd.DataFrame | None = None) -> pd.DataFrame:
    """Horizon-sampled far training set: per horizon k, that horizon's weather
    frame joined with issue-relative price (and outage) features. Shared by
    cmd_train and selftest so the lead plumbing is exercised offline."""
    frames = []
    for k, wxk in sorted(far_wx_by_k.items()):
        Xk = build_features(wxk)
        Xk = Xk.join(build_issue_lag_features(lmp, Xk.index, horizon_days=k))
        if outages is not None:
            Xk = Xk.join(build_outage_features(outages, Xk.index, horizon_days=k))
        frames.append(Xk.join(lmp["lmp"], how="inner"))
    return pd.concat(frames).sort_index()


def build_iso_features(load_fc: pd.Series, solar_fc: pd.Series, wind_fc: pd.Series,
                       index: pd.DatetimeIndex) -> pd.DataFrame:
    """CAISO day-ahead quantities aligned to the target hour (they are forecasts
    FOR hour t published before the bid, so no shift is applied)."""
    I = pd.DataFrame(index=index)
    I["load_fc"] = load_fc.reindex(index)
    I["solar_fc"] = solar_fc.reindex(index)
    I["wind_fc"] = wind_fc.reindex(index)
    I["net_load_fc"] = I["load_fc"] - I["solar_fc"] - I["wind_fc"]
    return I


def build_fuel_features(gas: pd.Series, ghg: pd.Series, index: pd.DatetimeIndex) -> pd.DataFrame:
    """gas_lag1 / ghg_lag1: strictly the prior LA-day's daily value.

    The value for LA day X lands on rows of day X+1, so target-day rows only
    ever read prices already published before the day-ahead bid.
    """
    F = pd.DataFrame(index=index)
    la_date = pd.Series(index.tz_convert(LA_TZ).date, index=index)
    for name, s in (("gas", gas), ("ghg", ghg)):
        if s is None or not len(s):
            F[f"{name}_lag1"] = np.nan
            continue
        daily = s.groupby(pd.Index(s.index.tz_convert(LA_TZ).date)).mean()
        full = pd.Series(daily.values, index=pd.DatetimeIndex(pd.to_datetime(daily.index)))
        # GHG allowance updates sparsely; gas can skip days -> forward-fill.
        full = full.reindex(pd.date_range(full.index.min(), full.index.max(), freq="D")).ffill()
        lag = full.shift(1, freq="D")  # day X's value becomes usable on day X+1
        F[f"{name}_lag1"] = la_date.map(pd.Series(lag.values, index=lag.index.date))
    return F
