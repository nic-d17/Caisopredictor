"""Model fitting: the quantile gradient-boosting model, the near and far training runs with
split-conformal widening and validation metrics, the ablation ladder, and the loading of the
training weather. scikit-learn is imported inside the functions that need it, so importing the
forecaster does not load it."""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pandas as pd

from caiso_dam.config import (
    WEATHER_FEATURES, CALENDAR_FEATURES, LAG_FEATURES, FUEL_FEATURES, ISO_FEATURES, OUTAGE_FEATURES,
    FEATURES, FAR_TRAIN_HORIZONS,
)
from caiso_dam.cache import _load_cache
from caiso_dam.vintage import select_issue_vintage


# ---------------------------------------------------------------------------
# Training
# ---------------------------------------------------------------------------

def _make_model(quantile: float):
    from sklearn.ensemble import HistGradientBoostingRegressor

    return HistGradientBoostingRegressor(
        loss="quantile",
        quantile=quantile,
        max_iter=500,
        learning_rate=0.06,
        max_leaf_nodes=63,
        min_samples_leaf=35,
        l2_regularization=1.0,
        random_state=0,
    )


def train_models(
    dataset: pd.DataFrame,
    val_days: int = 90,
    calib_days: int = 90,
    features: list[str] | None = None,
    label: str = "near",
) -> tuple[dict, dict]:
    """dataset: feature columns + 'lmp'. Returns (models_by_quantile, metrics).

    Split-conformal band calibration: the last `calib_days` of the training
    window are held out from fitting; conformity scores E = max(p10-y, y-p90)
    on that set give an 80th-percentile widening applied to both bounds at
    predict time (stored in metrics['conformal_widen']).
    """
    features = FEATURES if features is None else features
    df = dataset.dropna(subset=features + ["lmp"]).sort_index()
    min_days = val_days + calib_days + 60  # holdouts plus a sane fit minimum
    if len(df) < 24 * min_days:
        raise RuntimeError(
            f"Only {len(df)} rows after joining; need >= {min_days} days "
            f"({val_days} validation + {calib_days} calibration + 60 fit). "
            f"Fetch more history first."
        )

    cutoff = df.index.max() - pd.Timedelta(days=val_days)
    tr, va = df[df.index <= cutoff], df[df.index > cutoff]
    calib_cutoff = cutoff - pd.Timedelta(days=calib_days)
    fit, cal = tr[tr.index <= calib_cutoff], tr[tr.index > calib_cutoff]
    print(
        f"[train:{label}] {len(fit):,} fit rows through {calib_cutoff:%Y-%m-%d}, "
        f"{len(cal):,} calibration rows, {len(va):,} validation rows"
    )

    # Recency weighting: influence halves every 180 days of age, so the models
    # track the current price regime instead of averaging over three years.
    age_fit = (fit.index.max() - fit.index).total_seconds() / 86400.0
    w_fit = np.asarray(0.5 ** (age_fit / 180.0))
    age_full = (tr.index.max() - tr.index).total_seconds() / 86400.0
    w_full = np.asarray(0.5 ** (age_full / 180.0))

    # Only the interval models (P10/P90) are fit without the calibration window
    # — conformity scores use just those bounds. The P50 point forecast never
    # enters the scores, so it trains on the full window and pays no MAE cost.
    models = {}
    for q, frame, w in ((0.1, fit, w_fit), (0.5, tr, w_full), (0.9, fit, w_fit)):
        print(f"[train:{label}] fitting quantile {q:.2f} model on {len(frame):,} rows")
        m = _make_model(q)
        m.fit(frame[features], frame["lmp"], sample_weight=w)
        models[q] = m

    # Conformity scores on the held-out calibration window.
    y_cal = cal["lmp"].to_numpy()
    p10_cal = models[0.1].predict(cal[features])
    p90_cal = models[0.9].predict(cal[features])
    scores = np.maximum(p10_cal - y_cal, y_cal - p90_cal)
    widen = float(np.quantile(scores, 0.80))
    print(
        f"[train:{label}] conformal: {len(cal):,} calib scores, raw calib coverage "
        f"{np.mean((y_cal >= p10_cal) & (y_cal <= p90_cal)):.0%}, "
        f"80th-pct widening {widen:+.2f} $/MWh per bound"
    )

    p10 = models[0.1].predict(va[features])
    p50 = models[0.5].predict(va[features])
    p90 = models[0.9].predict(va[features])
    y = va["lmp"].to_numpy()
    cov_pre = float(np.mean((y >= np.minimum(p10, p50)) & (y <= np.maximum(p90, p50))))
    cov_post = float(
        np.mean((y >= np.minimum(p10 - widen, p50)) & (y <= np.maximum(p90 + widen, p50)))
    )

    # Same hour last week, via a time shift on the deduplicated series: the far
    # dataset repeats each timestamp once per horizon, where a positional shift
    # would silently misalign.
    lmp_ser = dataset["lmp"][~dataset.index.duplicated(keep="first")].sort_index()
    naive = lmp_ser.shift(freq="168h").reindex(va.index).to_numpy()
    mask = ~np.isnan(naive)

    # Fit-period P50 reference: what the point forecast would cost if it also
    # gave up the calibration window (reported for transparency).
    m_ref = _make_model(0.5)
    m_ref.fit(fit[features], fit["lmp"], sample_weight=w_fit)
    mae_fitonly = float(np.mean(np.abs(y - m_ref.predict(va[features]))))

    metrics = {
        "val_start": str(va.index.min()),
        "val_end": str(va.index.max()),
        "train_cutoff": str(cutoff),  # P50 trains through here; later rows are OOS
        "mae_p50": float(np.mean(np.abs(y - p50))),
        "rmse_p50": float(np.sqrt(np.mean((y - p50) ** 2))),
        "band_coverage_precal": cov_pre,
        "band_coverage_p10_p90": cov_post,
        "conformal_widen": widen,
        "bias_p50": float(np.mean(p50 - y)),
        "mae_p50_fit_only_ref": mae_fitonly,
        "mae_naive_weekly": float(np.mean(np.abs(y[mask] - naive[mask]))) if mask.any() else float("nan"),
    }

    # Lags-only reference (no weather, same data/weights as the shipped P50):
    # quantifies what weather adds beyond regime anchoring. Near set only.
    if all(f in features for f in LAG_FEATURES):
        lags_only = LAG_FEATURES + CALENDAR_FEATURES
        m_lo = _make_model(0.5)
        m_lo.fit(tr[lags_only], tr["lmp"], sample_weight=w_full)
        p50_lo = m_lo.predict(va[lags_only])
        metrics["mae_lags_only"] = float(np.mean(np.abs(y - p50_lo)))
        metrics["rmse_lags_only"] = float(np.sqrt(np.mean((y - p50_lo) ** 2)))

    print(
        f"[train:{label}] validation MAE {metrics['mae_p50']:.2f} $/MWh | RMSE {metrics['rmse_p50']:.2f} "
        f"| coverage {cov_pre:.0%} -> {cov_post:.0%} (pre -> post calibration) "
        f"| bias {metrics['bias_p50']:+.2f} "
        f"| weekly-persistence MAE {metrics['mae_naive_weekly']:.2f}"
    )
    extra = ""
    if "mae_lags_only" in metrics:
        extra = (f" | lags-only MAE {metrics['mae_lags_only']:.2f}"
                 f" | weather adds {metrics['mae_lags_only'] - metrics['mae_p50']:+.2f} MAE")
    print(
        f"[train:{label}] P50 without calib window would be MAE {mae_fitonly:.2f} "
        f"(shipped full-train P50 saves {mae_fitonly - metrics['mae_p50']:+.2f}){extra}"
    )
    if label == "near":  # formal gates apply to the day-ahead bundle
        gates = [
            ("beats weekly-persistence MAE", metrics["mae_p50"] < metrics["mae_naive_weekly"]),
            ("post-calibration coverage in [70%, 95%]", 0.70 <= cov_post <= 0.95),
            ("|bias| < 2 $/MWh", abs(metrics["bias_p50"]) < 2.0),
        ]
        for name, ok in gates:
            print(f"[gates] {'PASS' if ok else 'FAIL'}: {name}")
    return models, metrics


def run_ablation(dataset: pd.DataFrame, val_days: int) -> tuple[list[str], dict | None, dict | None]:
    """Cumulative ablation ladder in commit order, one fresh conformal
    calibration per row. Returns (kept_features, models, metrics) for the
    shipped near bundle; models/metrics are None if a retrain is needed."""
    cal_base = [c for c in CALENDAR_FEATURES
                if c not in ("day_before_holiday", "day_after_holiday", "observed_holiday")]
    lag4 = ["lag_1d", "lag_7d", "roll7_mean", "neg_share_30d"]
    g3 = ["vol_7d", "cong_share_7d", "day_before_holiday", "day_after_holiday", "observed_holiday"]
    ladder = [
        ("lags-only", None, lag4 + cal_base),
        ("lags+weather", None, lag4 + cal_base + WEATHER_FEATURES),
        ("+fuel/carbon", FUEL_FEATURES, lag4 + cal_base + WEATHER_FEATURES + FUEL_FEATURES),
        ("+ISO forecasts", ISO_FEATURES,
         lag4 + cal_base + WEATHER_FEATURES + FUEL_FEATURES + ISO_FEATURES),
        ("full (+free)", g3,
         lag4 + cal_base + WEATHER_FEATURES + FUEL_FEATURES + ISO_FEATURES + g3),
        ("+outages", OUTAGE_FEATURES,
         lag4 + cal_base + WEATHER_FEATURES + FUEL_FEATURES + ISO_FEATURES + g3
         + OUTAGE_FEATURES),
    ]
    rows = []
    for name, _, feats in ladder:
        mdls, m = train_models(dataset, val_days=val_days, features=feats, label=name)
        rows.append((name, feats, mdls, m))

    print("\n[ablation] 90-day holdout, fresh conformal calibration per row")
    print(f"{'model':<16} {'MAE':>6} {'dMAE':>6} {'RMSE':>6} {'cover':>6} {'bias':>7}  verdict")
    dropped_groups: list[list[str]] = []
    prev_mae = None
    for (name, group, feats), (_, _, mdls, m) in zip(
        [(n, g, f) for n, g, f in ladder], rows
    ):
        d = "" if prev_mae is None else f"{prev_mae - m['mae_p50']:+.2f}"
        verdict = ""
        if group is not None:
            if prev_mae - m["mae_p50"] >= 0.05:
                verdict = "keep"
            else:
                verdict = "DROP (<0.05 MAE)"
                dropped_groups.append(group)
        print(f"{name:<16} {m['mae_p50']:>6.2f} {d:>6} {m['rmse_p50']:>6.2f} "
              f"{m['band_coverage_p10_p90']:>6.0%} {m['bias_p50']:>+7.2f}  {verdict}")
        prev_mae = m["mae_p50"]

    # Permutation importance (P50 model of the full row, validation window).
    from sklearn.inspection import permutation_importance
    full_name, full_feats, full_models, full_metrics = rows[-1]
    df = dataset.dropna(subset=full_feats + ["lmp"]).sort_index()
    cutoff = df.index.max() - pd.Timedelta(days=val_days)
    va = df[df.index > cutoff]
    imp = permutation_importance(
        full_models[0.5], va[full_feats], va["lmp"],
        n_repeats=5, random_state=0, scoring="neg_mean_absolute_error",
    )
    top = sorted(zip(full_feats, imp.importances_mean, imp.importances_std),
                 key=lambda t: -t[1])[:15]
    print("\n[ablation] permutation importance, full-model P50 (dMAE when shuffled):")
    for f, mean, std in top:
        print(f"  {f:<18} {mean:+.3f} +/- {std:.3f}")

    dropped = [f for grp in dropped_groups for f in grp]
    kept = [f for f in rows[-1][1] if f not in dropped]
    if not dropped:
        return kept, full_models, full_metrics
    # Ladder marginals are order-dependent; a group that looked flat mid-ladder
    # can still carry weight jointly (interactions). Only drop if the joint
    # removal is actually ~free.
    print(f"[ablation] drop-rule candidate(s): {dropped}; testing joint removal")
    mdls_k, m_k = train_models(dataset, val_days=val_days, features=kept, label="shipped")
    if m_k["mae_p50"] - full_metrics["mae_p50"] >= 0.05:
        print(
            f"[ablation] joint removal costs {m_k['mae_p50'] - full_metrics['mae_p50']:+.2f} MAE "
            f"({m_k['mae_p50']:.2f} vs {full_metrics['mae_p50']:.2f}) - ladder marginal "
            f"understated the group; KEEPING {dropped}"
        )
        return rows[-1][1], full_models, full_metrics
    print(f"[ablation] shipping without dropped group(s): {dropped}")
    return kept, mdls_k, m_k


def _load_training_weather(data_dir: Path, source: str):
    """Returns (near_wx, far_wx_by_k). Forecast-vintage default: the near frame
    is the lead-1/2 seam over the prevrun era plus the (recency-weightless but
    schema-complete) histfcst splice for 2023 rows; far frames are per-horizon
    seams. era5 preserves the legacy hindsight path for all horizons."""
    if source == "era5":
        wx = _load_cache(data_dir / "weather_history.csv")
        if wx is None:
            raise SystemExit("Missing weather_history.csv. Run `fetch` first.")
        return wx, {k: wx for k in FAR_TRAIN_HORIZONS}
    wxp = _load_cache(data_dir / "weather_prevrun.csv")
    wxh = _load_cache(data_dir / "weather_histfcst.csv")
    if wxp is None or wxh is None:
        raise SystemExit("Missing forecast-vintage weather caches "
                         "(weather_prevrun.csv / weather_histfcst.csv). Run `fetch` first.")
    seam1 = select_issue_vintage(wxp, 1)
    splice = wxh[wxh.index < seam1.index.min()]
    near_wx = pd.concat([splice, seam1]).sort_index()
    far_by_k = {k: select_issue_vintage(wxp, k) for k in FAR_TRAIN_HORIZONS}
    return near_wx, far_by_k
