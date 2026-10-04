"""Quantile estimation and the walk-forward issue-time layer. `estimate_for_frame` applies a bundle
with an optional shift and widening; the walk-forward functions derive the per-hour recentering and
the per-block trailing conformal band from the delivery days already published at each issue (the
issue day and earlier). The layer's window constants live here with it."""

from __future__ import annotations

from datetime import date, timedelta

import numpy as np
import pandas as pd

from caiso_dam.config import LA_TZ


# ---------------------------------------------------------------------------
# Prediction
# ---------------------------------------------------------------------------

def estimate_for_frame(bundle: dict, X: pd.DataFrame,
                       widen: float | np.ndarray | None = None,
                       shift: float | np.ndarray = 0.0) -> pd.DataFrame:
    """Quantile predictions with conformal widening.

    widen=None uses the bundle's trained widening; widen=0.0 yields the raw
    quantiles (used by the walk-forward layer, which recomputes the band from
    trailing recentered errors). shift is a location correction subtracted
    from all three quantiles BEFORE widening (trailing recentering c_k).
    """
    feats = bundle["features"]
    missing = [f for f in feats if f not in X.columns]
    if missing:
        raise RuntimeError(f"Feature columns missing at predict time: {missing}")
    Xs = X[feats]
    if widen is None:
        widen = float(bundle.get("conformal_widen", 0.0))  # 0.0 for pre-conformal bundles
    p10 = bundle["models"][0.1].predict(Xs) - shift - widen
    p50 = bundle["models"][0.5].predict(Xs) - shift
    p90 = bundle["models"][0.9].predict(Xs) - shift + widen
    out = pd.DataFrame(
        {"p10": np.minimum(p10, p50), "p50": p50, "p90": np.maximum(p90, p50)}, index=X.index
    )
    return out


# ---------------------------------------------------------------------------
# Walk-forward issue-time layer: trailing recentering + trailing conformal
# ---------------------------------------------------------------------------

RECENTER_DAYS, RECENTER_MIN = 14, 7     # scalar-fallback trailing mean of (P50 - actual)
RECENTER_H_DAYS, RECENTER_H_MIN = 28, 14  # per-hour recentering: window / min obs per hour
TRAILCONF_DAYS, TRAILCONF_MIN = 30, 14  # trailing 80th-pct conformity band
HE_ALL = pd.RangeIndex(1, 25, name="he")
# Band blocks: the conformity distribution differs sharply between the solar
# trough and the evening ramp (OOS coverage 59% at HE15 vs 80% overnight under
# the single pooled w), so w is estimated per block rather than per hour to
# keep ~7-9x more observations per estimate than a per-hour w would have.
HOUR_BLOCK = {h: ("night" if h <= 7 else "solar" if h <= 16 else
                  "ramp" if h <= 21 else "eve") for h in range(1, 25)}


def _walk_forward_cw(T: date, horizon_days: int, days: list, e_hour: dict,
                     ep_hour: dict, base_widen: float | None
                     ) -> tuple[pd.Series, pd.Series | None]:
    """Per-PT-hour (c, w) Series (index HE 1..24) for delivery day T issued at
    horizon k, strictly walk-forward: only delivery days <= T - k (scored by
    the 10:00 PT issue moment) contribute.
    c: per-hour mean error over the trailing RECENTER_H_DAYS days for hours
    with >= RECENTER_H_MIN observations; hours short of that fall back to the
    scalar RECENTER_DAYS-day mean (>= RECENTER_MIN days, else 0). The bias is
    hour-shaped (solar trough under-forecast, evening over-forecast), which a
    daily scalar cancels to ~0 by construction.
    w: per-HOUR_BLOCK 80th pct of pooled hourly E' over the trailing
    TRAILCONF_DAYS days (>= TRAILCONF_MIN days, else base_widen everywhere)."""
    cutoff = T - timedelta(days=horizon_days)
    hist = [d for d in days if d <= cutoff and d in e_hour]
    last_c = hist[-RECENTER_DAYS:]
    c0 = (float(np.mean([float(e_hour[d].mean()) for d in last_c]))
          if len(last_c) >= RECENTER_MIN else 0.0)
    c = pd.Series(c0, index=HE_ALL, dtype=float)
    last_h = hist[-RECENTER_H_DAYS:]
    if last_h:
        eh = pd.concat([e_hour[d] for d in last_h])
        g = eh.groupby(level=0).agg(["mean", "count"])
        ok = g.index[g["count"] >= RECENTER_H_MIN]
        c.loc[ok] = g.loc[ok, "mean"]
    last_w = hist[-TRAILCONF_DAYS:]
    if len(last_w) >= TRAILCONF_MIN:
        ep = pd.concat([ep_hour[d] for d in last_w])
        blk = np.array([HOUR_BLOCK[h] for h in ep.index])
        w = pd.Series(float(np.quantile(ep.to_numpy(), 0.80)), index=HE_ALL, dtype=float)
        for b in set(blk):
            hours = [h for h in HE_ALL if HOUR_BLOCK[h] == b]
            w.loc[hours] = float(np.quantile(ep.to_numpy()[blk == b], 0.80))
    elif base_widen is None:
        w = None
    else:
        w = pd.Series(float(base_widen), index=HE_ALL, dtype=float)
    return c, w


def _walk_forward_state(raw: pd.DataFrame, y: pd.Series, horizon_days: int,
                        base_widen: float | None, recenter: bool = True):
    """Chronological per-delivery-day error state for the walk-forward layer.

    For each delivery day D (with actuals) records the per-hour P50 errors and
    the hourly conformity scores E' computed with the per-hour recentering c
    that was in force when D was issued - later issues consume exactly what a
    live system would have logged."""
    la = raw.index.tz_convert(LA_TZ)
    la_day = pd.Index(la.date)
    la_he = pd.Index(la.hour + 1)
    days = sorted(set(la_day))
    zero = pd.Series(0.0, index=HE_ALL)
    e_hour: dict = {}
    ep_hour: dict = {}
    c_by_day: dict = {}
    w_by_day: dict = {}
    for T in days:
        c, w = _walk_forward_cw(T, horizon_days, days, e_hour, ep_hour, base_widen)
        if not recenter:
            c = zero
        m = la_day == T
        he = la_he[m]
        p10 = raw.loc[m, "p10"].to_numpy()
        p50 = raw.loc[m, "p50"].to_numpy()
        p90 = raw.loc[m, "p90"].to_numpy()
        yy = y.loc[m].to_numpy()
        cr = c.reindex(he).to_numpy()
        c_by_day[T], w_by_day[T] = c, w
        e_hour[T] = pd.Series(p50 - yy, index=he)
        ep_hour[T] = pd.Series(np.maximum((p10 - cr) - yy, yy - (p90 - cr)), index=he)
    return days, e_hour, ep_hour, c_by_day, w_by_day


def apply_walk_forward(raw: pd.DataFrame, y: pd.Series, horizon_days: int,
                       base_widen: float, recenter: bool = True) -> pd.DataFrame:
    """Recentred + trailing-conformal quantiles for a historical frame.
    raw must be UNwidened quantiles (estimate_for_frame(..., widen=0.0)).
    recenter=False keeps P50 untouched (naive engine: band only)."""
    days, e_hour, ep_hour, c_by, w_by = _walk_forward_state(
        raw, y, horizon_days, base_widen, recenter=recenter)
    la = raw.index.tz_convert(LA_TZ)
    la_day = pd.Index(la.date)
    la_he = pd.Index(la.hour + 1)
    c = np.array([float(c_by[d][h]) for d, h in zip(la_day, la_he)])
    w = np.array([float(w_by[d][h]) for d, h in zip(la_day, la_he)])
    p50 = raw["p50"].to_numpy() - c
    p10 = raw["p10"].to_numpy() - c - w
    p90 = raw["p90"].to_numpy() - c + w
    return pd.DataFrame({"p10": np.minimum(p10, p50), "p50": p50,
                         "p90": np.maximum(p90, p50), "c": c, "w": w}, index=raw.index)
