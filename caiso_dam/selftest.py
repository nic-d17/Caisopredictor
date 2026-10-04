"""`selftest`: the whole pipeline on synthetic weather and prices, with no file or network I/O:
every feature builder, near and far training, the leakage and vintage guards and the walk-forward
truncation proof. It has a module of its own because it reaches almost every other one."""

from __future__ import annotations

from datetime import timedelta

import numpy as np
import pandas as pd

from caiso_dam.config import (
    LA_TZ, LOAD_CITIES, WIND_SITES, SOLAR_SITES, FEATURES, FAR_FEATURES, FAR_TRAIN_HORIZONS,
)
from caiso_dam.vintage import select_issue_vintage
from caiso_dam.features import (
    build_outage_features, build_features, build_lag_features, build_far_dataset,
    build_iso_features, build_fuel_features,
)
from caiso_dam.training import train_models
from caiso_dam.walkforward import (
    estimate_for_frame, _walk_forward_cw, _walk_forward_state, apply_walk_forward,
)
from caiso_dam.guards import assert_day_ahead_safe


# ---------------------------------------------------------------------------
# Self test on synthetic data (no network required)
# ---------------------------------------------------------------------------

def selftest() -> None:
    print("[selftest] generating synthetic weather and prices (no network)")
    rng = np.random.default_rng(0)
    idx = pd.date_range("2024-01-01", periods=24 * 420, freq="h", tz="UTC")
    n = len(idx)
    la_hour = idx.tz_convert(LA_TZ).hour.to_numpy()
    doy = idx.dayofyear.to_numpy()

    def temp_series(base: float) -> np.ndarray:
        seasonal = 9.0 * np.sin(2 * np.pi * (doy - 100) / 365.25)
        diurnal = 6.0 * np.sin(2 * np.pi * (la_hour - 9) / 24.0)
        return base + seasonal + diurnal + rng.normal(0, 1.5, n)

    sun = np.maximum(0.0, np.sin(np.pi * (la_hour - 6) / 12.0))
    data = {}
    for name, _, _, _ in LOAD_CITIES:
        data[f"temperature_2m__{name}"] = temp_series(17.0 + rng.normal(0, 1))
        data[f"relative_humidity_2m__{name}"] = np.clip(55 + rng.normal(0, 8, n), 5, 100)
        data[f"shortwave_radiation__{name}"] = 750 * sun * (1 - 0.3 * rng.random(n))
        data[f"wind_speed_10m__{name}"] = np.abs(rng.normal(4, 2, n))
        data[f"cloud_cover__{name}"] = np.clip(rng.normal(30, 20, n), 0, 100)
    for name, _, _ in WIND_SITES + SOLAR_SITES:
        data[f"temperature_2m__{name}"] = temp_series(18.0)
        data[f"relative_humidity_2m__{name}"] = np.clip(45 + rng.normal(0, 8, n), 5, 100)
        data[f"shortwave_radiation__{name}"] = 850 * sun * (1 - 0.2 * rng.random(n))
        data[f"wind_speed_10m__{name}"] = np.abs(rng.normal(6, 3, n))
        data[f"cloud_cover__{name}"] = np.clip(rng.normal(20, 15, n), 0, 100)
    wx = pd.DataFrame(data, index=idx)

    X = build_features(wx)

    # Synthetic fuel/carbon: gas as a positive random walk, GHG as a slow drift
    # published only every few days (exercises the forward-fill).
    gas = pd.Series(np.abs(4.0 + np.cumsum(rng.normal(0, 0.05, n))), index=idx, name="gas")
    ghg_daily_idx = idx[:: 24 * 3]
    ghg = pd.Series(30.0 + 0.01 * np.arange(len(ghg_daily_idx)), index=ghg_daily_idx, name="ghg")
    fuel = build_fuel_features(gas, ghg, idx)
    X = X.join(fuel)

    # Synthetic ISO day-ahead quantities, correlated with the weather drivers.
    load_fc = pd.Series(25000 + 900 * X["cdd"] + 300 * X["hdd"] + rng.normal(0, 300, n), index=idx)
    solar_fc = pd.Series(9.0 * X["rad_solar"] + rng.normal(0, 150, n), index=idx).clip(lower=0)
    wind_fc = pd.Series(2500 * X["wind_pw"] + rng.normal(0, 100, n), index=idx).clip(lower=0)
    X = X.join(build_iso_features(load_fc, solar_fc, wind_fc, idx))

    # Synthetic daily outage report: seasonal planned + spiky forced component,
    # with a few missing report days to exercise the as-of fallback.
    n_days = n // 24
    day_idx = pd.date_range(idx[0].normalize(), periods=n_days, freq="D", tz="UTC")
    planned = 3000 + 1500 * np.sin(2 * np.pi * np.arange(n_days) / 365.0)
    forced = np.abs(2000 + np.cumsum(rng.normal(0, 120, n_days)))
    outages_synth = pd.DataFrame(
        {"outage_mw": planned + forced, "outage_forced_mw": forced}, index=day_idx)
    outages_synth = outages_synth.drop(outages_synth.index[100:103])  # missing days
    X = X.join(build_outage_features(outages_synth, idx, horizon_days=1))

    evening = ((X["hour"] >= 18) & (X["hour"] <= 21)).astype(float)
    y = (
        32.0
        + 3.0 * X["cdd"]
        + 1.0 * X["hdd"]
        - 0.035 * X["rad_solar"]
        - 8.0 * X["wind_pw"]
        + 12.0 * evening
        + 2.0 * (X["gas_lag1"] - 4.0)
        + rng.normal(0, 6, n)
        + np.where(rng.random(n) < 0.01, rng.exponential(40, n), 0.0)
    )
    y = pd.Series(y, index=idx, name="lmp")
    # Synthetic congestion component: episodic, mostly small and negative.
    mcc = pd.Series(np.where(rng.random(n) < 0.3, rng.normal(-3, 4, n), 0.0), index=idx)
    lmp_frame = pd.DataFrame({"lmp": y, "mcc": mcc})
    X = X.join(build_lag_features(lmp_frame, idx))
    dataset = X.copy()
    dataset["lmp"] = y

    # Leakage tripwire must fire on data crossing the target-day boundary.
    probe_day = idx[-24].tz_convert(LA_TZ).date()
    try:
        assert_day_ahead_safe(probe_day, lmp=lmp_frame)
        raise SystemExit("selftest FAIL: leakage guard did not fire")
    except AssertionError:
        pass
    assert_day_ahead_safe(probe_day, lmp=lmp_frame[lmp_frame.index < pd.Timestamp(f"{probe_day}", tz=LA_TZ)])

    models, metrics = train_models(dataset, val_days=45)
    assert metrics["mae_p50"] < 10.0, f"selftest MAE too high: {metrics['mae_p50']:.2f}"
    assert 0.55 <= metrics["band_coverage_p10_p90"] <= 0.99, "selftest band coverage off"

    # Far-horizon bundle machinery must run end to end: horizon-sampled
    # issue-relative price features joined with per-horizon seam weather.
    # Synthetic previous-runs cache: lead-N values = truth + noise growing in N.
    prev_cols = {}
    for c in wx.columns:
        v, site = c.split("__")
        for lead in range(1, 8):
            prev_cols[f"{v}_previous_day{lead}__{site}"] = (
                wx[c].to_numpy() + rng.normal(0, 0.3 * lead, n)
            )
    wx_prev = pd.DataFrame(prev_cols, index=idx)

    # Vintage tripwire: illegal horizons and missing leads must raise.
    for bad_k in (0, 8):
        try:
            select_issue_vintage(wx_prev, bad_k)
            raise SystemExit(f"selftest FAIL: vintage guard passed k={bad_k}")
        except AssertionError:
            pass
    try:
        select_issue_vintage(wx_prev.drop(columns=[f"temperature_2m_previous_day3__{LOAD_CITIES[0][0]}"]),
                             3)
        raise SystemExit("selftest FAIL: vintage guard passed missing lead column")
    except AssertionError:
        pass
    seam3 = select_issue_vintage(wx_prev, 3)
    assert list(seam3.columns) == list(wx.columns), "seam frame schema mismatch"

    # Walk-forward layer: recentering must remove a constant bias, and the
    # truncation proof must hold (no future dependence in c or w).
    wf_idx = pd.date_range("2025-01-01", periods=24 * 60, freq="h", tz="UTC")
    truth = pd.Series(30 + rng.normal(0, 3, len(wf_idx)), index=wf_idx)
    biased = pd.DataFrame({"p10": truth - 5 + 4.0, "p50": truth + 4.0,
                           "p90": truth + 5 + 4.0}, index=wf_idx)
    adj = apply_walk_forward(biased, truth, 2, base_widen=1.0)
    wf_days = pd.Index(wf_idx.tz_convert(LA_TZ).date)
    tail = wf_days >= wf_idx[24 * 30].tz_convert(LA_TZ).date()
    resid = (adj["p50"] - truth)[tail]
    assert abs(resid.mean()) < 0.5, f"recentering failed to remove bias: {resid.mean():.2f}"
    T_wf = wf_idx[24 * 45].tz_convert(LA_TZ).date()
    keep = wf_days <= T_wf - timedelta(days=2)
    st = _walk_forward_state(biased[keep], truth[keep], 2, 1.0)
    c_t, w_t = _walk_forward_cw(T_wf, 2, st[0], st[1], st[2], 1.0)
    dm = wf_days == T_wf
    he_dm = pd.Index(wf_idx.tz_convert(LA_TZ).hour + 1)[dm]
    assert (np.allclose(c_t.reindex(he_dm).to_numpy(), adj.loc[dm, "c"].to_numpy())
            and np.allclose(w_t.reindex(he_dm).to_numpy(), adj.loc[dm, "w"].to_numpy())), \
        "walk-forward truncation proof failed"

    far_wx_by_k = {k: select_issue_vintage(wx_prev, k) for k in FAR_TRAIN_HORIZONS}
    dataset_far = build_far_dataset(far_wx_by_k, lmp_frame, outages_synth)
    _, metrics_far = train_models(dataset_far, val_days=45, features=FAR_FEATURES, label="far")
    assert metrics_far["mae_p50"] < 12.0, f"selftest far MAE too high: {metrics_far['mae_p50']:.2f}"

    # Horizon-aware guard: data through the issue day passes, anything later fires.
    issue = probe_day - timedelta(days=3)
    ok_frame = lmp_frame[lmp_frame.index < pd.Timestamp(f"{issue + timedelta(days=1)}", tz=LA_TZ)]
    assert_day_ahead_safe(probe_day, issue=issue, lmp=ok_frame)
    try:
        assert_day_ahead_safe(probe_day, issue=issue, lmp=lmp_frame)
        raise SystemExit("selftest FAIL: horizon-aware leakage guard did not fire")
    except AssertionError:
        pass

    bundle = {
        "models": models,
        "features": FEATURES,
        "node": "SELFTEST",
        "conformal_widen": metrics["conformal_widen"],
    }
    target = idx[-30].tz_convert(LA_TZ).date()
    la_dates = np.array(X.index.tz_convert(LA_TZ).date)
    sel = X[la_dates == target]
    est = estimate_for_frame(bundle, sel)
    assert len(est) >= 23, f"expected ~24 hourly rows, got {len(est)}"
    print(f"[selftest] produced {len(est)} hourly estimates for {target}")
    print("[selftest] OK - environment and pipeline logic look good")
