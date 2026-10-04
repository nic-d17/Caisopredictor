"""The issue path. `cmd_predict` picks the engine (the routing table decides for horizons beyond
one day); `predict_date` refreshes the caches, builds the near or far features, applies the
walk-forward layer and passes the estimate to `_emit_forecast`, which writes the forecast CSV,
never over an issue made before the bid deadline, and then its chart. `predict_naive` is the
naive-weekly engine."""

from __future__ import annotations

import json
from datetime import date, timedelta
from pathlib import Path

import joblib
import numpy as np
import pandas as pd

from caiso_dam.config import (
    LA_TZ, LAG_FEATURES, FUEL_FEATURES, ISO_FEATURES, OUTAGE_FEATURES, ISSUE_PRICE_FEATURES,
    FAR_TRAIN_HORIZONS,
)
from caiso_dam.cache import _save_cache, _load_cache
from caiso_dam.oasis import (
    fetch_dam_lmp, fetch_gas_prices, fetch_ghg_prices, fetch_load_forecast, fetch_ren_forecast,
)
from caiso_dam.outages import fetch_outages
from caiso_dam.weather import fetch_weather_prevrun, fetch_weather_forecast
from caiso_dam.vintage import select_issue_vintage
from caiso_dam.features import (
    build_outage_features, build_features, build_lag_features, build_issue_lag_features,
    build_iso_features, build_fuel_features,
)
from caiso_dam.walkforward import estimate_for_frame, _walk_forward_cw, _walk_forward_state
from caiso_dam.guards import assert_day_ahead_safe
from caiso_dam.plotting import _plot_curve


def _refresh_source(label: str, cache_name: str, fetcher, node_args, start, end, data_dir):
    """Incremental refresh with stale-cache fallback; requires an existing cache."""
    if _load_cache(data_dir / f"{cache_name}.csv") is None:
        raise SystemExit(f"No {cache_name} cache for {label} features. Run `fetch` first.")
    try:
        return fetcher(*node_args, start, end, data_dir)
    except Exception as e:  # noqa: BLE001 - stale cache may still cover the lags
        print(f"[predict] WARNING: {label} refresh failed ({e}); using cached data")
        return _load_cache(data_dir / f"{cache_name}.csv")


def predict_date(bundles: dict, target: date, out_dir: Path, data_dir: Path) -> pd.DataFrame:
    today_la = pd.Timestamp.now(tz=LA_TZ).date()
    days_ahead = (target - today_la).days
    if days_ahead > 15:
        raise SystemExit(f"{target} is beyond the ~16 day weather forecast horizon.")
    forecast_days = int(np.clip(days_ahead + 2, 3, 16))

    near, far = bundles.get("near"), bundles.get("far")
    node = (near or far)["node"]

    # Sources published before the 10:00 PT D-1 bid. The refresh window ends one
    # day past the last publishable delivery day (prices for D+1 publish ~13:00
    # today, so today+2 is the horizon); the extra day covers the PT hours of
    # D-1 whose UTC stamps land on day D. OASIS omits unpublished intervals.
    refresh_start = today_la - timedelta(days=14)
    refresh_end = min(target, today_la + timedelta(days=2)) + timedelta(days=1)
    bid_boundary = pd.Timestamp(f"{target}", tz=LA_TZ)
    needs_lmp = any(
        b is not None and any(f in b["features"] for f in LAG_FEATURES + ISSUE_PRICE_FEATURES)
        for b in (near, far)
    )
    lmp = None
    if needs_lmp:  # legacy weather-only bundles skip the price machinery
        print("[predict] refreshing DAM LMP cache for price-lag features")
        lmp = _refresh_source("lag", f"lmp_{node}", fetch_dam_lmp, (node,),
                              refresh_start, refresh_end, data_dir)
        # Bid-time truncation: the cache may hold prices on/after the target day
        # (published 13:00 PT on D-1, after the 10:00 bid) - drop them before
        # building features, then let the tripwire prove it.
        lmp = lmp[lmp.index < bid_boundary]
        assert_day_ahead_safe(target, lmp=lmp)

    print(f"[predict] fetching weather forecast ({forecast_days} days ahead, 2 days back)")
    wx = fetch_weather_forecast(forecast_days=forecast_days, past_days=2)
    # Persist the live frame: these snapshots are the ground truth for
    # validating the training seam (which run does the API serve at this
    # hour, and were seam-boundary hours truly available at issue?).
    snap_dir = data_dir / "wx_snapshots"
    snap_dir.mkdir(parents=True, exist_ok=True)
    snap_path = snap_dir / f"wx_{pd.Timestamp.now(tz='UTC'):%Y%m%dT%H%M}Z_{target}.csv"
    _save_cache(wx, snap_path)
    print(f"[predict] weather snapshot -> {snap_path}")

    # Declared-vintage check: a bundle trained on seam frames must be served
    # by the live forecast API (always vintage-legal); an era5-trained bundle
    # gets a loud warning - it was certified on hindsight inputs.
    if any(b is not None and b.get("weather_source") != "fcst" for b in (near, far)):
        print("[predict] WARNING: bundle trained on ERA5 hindsight weather; "
              "live skill will be below its validation metrics")

    # Try the full-featured near bundle for D+1 only: the backtest certifies
    # k=2 on the far bundle under the morning-of-issue convention, and an
    # afternoon k=2 run must not silently ship a different (uncertified)
    # near-bundle forecast recentered with k=1 error statistics.
    chosen, sel = None, None
    if near is not None and days_ahead <= 1:
        gas = ghg = load_fc = ren_fc = None
        if any(f in near["features"] for f in FUEL_FEATURES):
            gas = _refresh_source("fuel", "gas_socal_citygate", fetch_gas_prices, (),
                                  refresh_start, refresh_end, data_dir)
            ghg = _refresh_source("fuel", "ghg_allowance", fetch_ghg_prices, (),
                                  refresh_start, refresh_end, data_dir)
            gas = gas[gas.index < bid_boundary]
            ghg = ghg[ghg.index < bid_boundary]
            assert_day_ahead_safe(target, gas=gas, ghg=ghg)
        if any(f in near["features"] for f in ISO_FEATURES):
            iso_end = target + timedelta(days=2)  # forecasts extend past today
            load_fc = _refresh_source("ISO", "load_fc_2da", fetch_load_forecast, (),
                                      refresh_start, iso_end, data_dir)
            ren_fc = _refresh_source("ISO", "ren_fc_dam_SP15", fetch_ren_forecast, (),
                                     refresh_start, iso_end, data_dir)
        outages = None
        if any(f in near["features"] for f in OUTAGE_FEATURES):
            outages = _refresh_source("outage", "outages_daily", fetch_outages, (),
                                      refresh_start, min(target, today_la + timedelta(days=1)),
                                      data_dir)

        X = build_features(wx)
        if any(f in near["features"] for f in LAG_FEATURES):
            X = X.join(build_lag_features(lmp, X.index))
        if gas is not None:
            X = X.join(build_fuel_features(gas["gas"], ghg["ghg"], X.index))
        if load_fc is not None:
            X = X.join(build_iso_features(load_fc["load_fc"], ren_fc["solar_fc"],
                                          ren_fc["wind_fc"], X.index))
        if outages is not None:
            X = X.join(build_outage_features(outages, X.index, horizon_days=1))
        la_dates = np.array(X.index.tz_convert(LA_TZ).date)
        sel_near = X[la_dates == target]
        if sel_near.empty:
            raise SystemExit(f"No forecast hours found for {target}. Try a nearer date.")
        na = sel_near[near["features"]].isna()
        if na.to_numpy().any():
            missing = sorted(na.any(axis=0)[na.any(axis=0)].index.tolist())
            if far is None:
                raise SystemExit(
                    f"Features incomplete for {target} ({missing}) and no far-horizon "
                    f"bundle available. Retrain, or try again after the sources publish."
                )
            print(f"[predict] near-bundle features unpublished for {target}: {missing}; "
                  f"falling back to the far-horizon bundle")
        else:
            chosen, sel = near, sel_near

    if chosen is None:
        if far is None:
            raise SystemExit("No far-horizon bundle saved. Run `train` first.")
        # Issue-relative features: anchor at today (the last published delivery
        # day), truncate the price series there, and let the tripwire prove it.
        issue = today_la
        k = max(days_ahead, 1)
        lmp_issue = lmp[lmp.index < pd.Timestamp(f"{issue + timedelta(days=1)}", tz=LA_TZ)]
        assert_day_ahead_safe(target, issue=issue, lmp=lmp_issue)
        Xf = build_features(wx)
        Xf = Xf.join(build_issue_lag_features(lmp_issue, Xf.index, horizon_days=k))
        if any(f in far["features"] for f in OUTAGE_FEATURES):
            out_far = _refresh_source("outage", "outages_daily", fetch_outages, (),
                                      refresh_start, today_la + timedelta(days=1), data_dir)
            Xf = Xf.join(build_outage_features(out_far, Xf.index, horizon_days=k))
        la_dates = np.array(Xf.index.tz_convert(LA_TZ).date)
        sel_far = Xf[la_dates == target]
        if sel_far.empty:
            raise SystemExit(f"No forecast hours found for {target}. Try a nearer date.")
        if not (min(FAR_TRAIN_HORIZONS) <= k <= max(FAR_TRAIN_HORIZONS)):
            print(f"[predict] NOTE: horizon k={k} outside trained range "
                  f"{min(FAR_TRAIN_HORIZONS)}-{max(FAR_TRAIN_HORIZONS)}; "
                  f"the model extrapolates flat in horizon_days")
        na = sel_far[far["features"]].isna()
        if na.to_numpy().any():
            missing = sorted(na.any(axis=0)[na.any(axis=0)].index.tolist())
            raise SystemExit(
                f"Far-horizon features incomplete for {target}: {missing}. lag_recent "
                f"needs the issue day's prices and the regime windows need the trailing "
                f"30 days; rebuild history with `fetch` if the cache has holes."
            )
        chosen, sel = far, sel_far

    kind = "near" if chosen is near else "far"
    print(f"[predict] using {kind} bundle ({len(chosen['features'])} features)")

    # Walk-forward issue-time layer: trailing recentering + trailing conformal,
    # computed by scoring the bundle's own simulated issues over the trailing
    # weeks from caches (strictly <= issue-day actuals; same rules as backtest).
    # The prevrun cache must be refreshed here — only `fetch` otherwise extends
    # it, and a frozen cache silently freezes c/w weeks in the past.
    k_eff = max(days_ahead, 1)
    c_t, w_t = None, None
    if _load_cache(data_dir / "weather_prevrun.csv") is not None:
        _refresh_source("prevrun weather", "weather_prevrun", fetch_weather_prevrun,
                        (), today_la - timedelta(days=70), today_la, data_dir)
    hist = _trailing_issue_rows(chosen, k_eff, data_dir, node, lmp)
    if hist is not None and len(hist):
        raw_h = estimate_for_frame(chosen, hist, widen=0.0)
        st_days, st_e, st_ep, _, _ = _walk_forward_state(raw_h, hist["lmp"], k_eff, None)
        c_t, w_t = _walk_forward_cw(target, k_eff, st_days, st_e, st_ep, None)
        last_scored = max(st_days) if st_days else None
        if last_scored is not None and (target - last_scored).days > k_eff + 3:
            print(f"[predict] WARNING: walk-forward layer STALE — last scored "
                  f"delivery day is {last_scored} for target {target}; shipping "
                  f"c=0 and the bundle band instead of a weeks-old correction")
            c_t, w_t = None, None
    c_msg = "0" if c_t is None else f"mean {c_t.mean():+.2f} [{c_t.min():+.2f}..{c_t.max():+.2f}]"
    w_msg = "bundle" if w_t is None else f"mean {w_t.mean():.2f} [{w_t.min():.2f}..{w_t.max():.2f}]"
    print(f"[predict] walk-forward layer at k={k_eff}: per-hour shift c={c_msg}, "
          f"per-block band w={w_msg} "
          f"({len(hist) // 24 if hist is not None else 0} trailing scored days)")
    he_sel = pd.Index(sel.index.tz_convert(LA_TZ).hour + 1)
    shift = 0.0 if c_t is None else c_t.reindex(he_sel).to_numpy()
    widen = None if w_t is None else w_t.reindex(he_sel).to_numpy()
    est = estimate_for_frame(chosen, sel, widen=widen, shift=shift)
    gen = (f"{chosen.get('weather_source', 'era5')}"
           f"@{str(chosen.get('trained_at', 'unknown'))[:10]}+wf")
    return _emit_forecast(est, node, target, out_dir, gen)


def _trailing_issue_rows(bundle: dict, k: int, data_dir: Path, node: str,
                         lmp: pd.DataFrame, days_back: int = 60) -> pd.DataFrame | None:
    """Feature rows + actuals for the bundle's horizon-k issues over the
    trailing weeks, built from caches (seam weather). Returns None when the
    prevrun cache is absent (era5-legacy setups skip the layer)."""
    wxp = _load_cache(data_dir / "weather_prevrun.csv")
    if wxp is None or lmp is None:
        return None
    start = pd.Timestamp.now(tz="UTC") - pd.Timedelta(days=days_back)
    wx = select_issue_vintage(wxp[wxp.index >= start - pd.Timedelta(days=2)], min(k, 7))
    X = build_features(wx)
    if any(f in bundle["features"] for f in LAG_FEATURES):
        X = X.join(build_lag_features(lmp, X.index))
    if any(f in bundle["features"] for f in ISSUE_PRICE_FEATURES):
        X = X.join(build_issue_lag_features(lmp, X.index, horizon_days=k))
    if any(f in bundle["features"] for f in FUEL_FEATURES):
        gas = _load_cache(data_dir / "gas_socal_citygate.csv")
        ghg = _load_cache(data_dir / "ghg_allowance.csv")
        if gas is None or ghg is None:
            return None
        X = X.join(build_fuel_features(gas["gas"], ghg["ghg"], X.index))
    if any(f in bundle["features"] for f in ISO_FEATURES):
        load_fc = _load_cache(data_dir / "load_fc_2da.csv")
        ren_fc = _load_cache(data_dir / "ren_fc_dam_SP15.csv")
        if load_fc is None or ren_fc is None:
            return None
        X = X.join(build_iso_features(load_fc["load_fc"], ren_fc["solar_fc"],
                                      ren_fc["wind_fc"], X.index))
    if any(f in bundle["features"] for f in OUTAGE_FEATURES):
        outages = _load_cache(data_dir / "outages_daily.csv")
        if outages is None:
            return None
        X = X.join(build_outage_features(outages, X.index, horizon_days=k))
    return X.join(lmp["lmp"], how="inner").dropna(subset=bundle["features"] + ["lmp"])


def predict_naive(target: date, out_dir: Path, data_dir: Path, node: str) -> pd.DataFrame:
    """Naive engine: P50 = naive_weekly (same PT hour, delivery day T-7,
    issue-legal at every k <= 7) with a conformal band from trailing naive
    errors under the same walk-forward discipline as the model layer."""
    today_la = pd.Timestamp.now(tz=LA_TZ).date()
    k = max((target - today_la).days, 1)
    if k > 7:
        raise SystemExit(f"naive engine reaches D+7 (needs T-7 published); k={k}")
    lmp = _refresh_source("lag", f"lmp_{node}", fetch_dam_lmp, (node,),
                          today_la - timedelta(days=14),
                          min(target, today_la + timedelta(days=2)) + timedelta(days=1), data_dir)
    bid_boundary = pd.Timestamp(f"{target}", tz=LA_TZ)
    lmp = lmp[lmp.index < bid_boundary]
    assert_day_ahead_safe(target, issue=today_la, lmp=lmp[lmp.index < pd.Timestamp(
        f"{today_la + timedelta(days=1)}", tz=LA_TZ)])

    idx_t = pd.date_range(pd.Timestamp(f"{target}", tz=LA_TZ),
                          pd.Timestamp(f"{target + timedelta(days=1)}", tz=LA_TZ)
                          - pd.Timedelta(hours=1), freq="h").tz_convert("UTC")
    nw_t = build_issue_lag_features(lmp, idx_t, horizon_days=7)["lag_recent"]
    if nw_t.isna().any():
        raise SystemExit(f"naive engine: T-7 prices incomplete for {target}")

    hist_idx = lmp.index[lmp.index >= lmp.index.max() - pd.Timedelta(days=60)]
    nh = build_issue_lag_features(lmp, hist_idx, horizon_days=7)["lag_recent"]
    hist_ok = ~nh.isna()
    n_raw = pd.DataFrame({"p10": nh[hist_ok], "p50": nh[hist_ok], "p90": nh[hist_ok]})
    y_h = lmp["lmp"].reindex(n_raw.index)
    st_days, st_e, st_ep, _, _ = _walk_forward_state(n_raw, y_h, k, None, recenter=False)
    _, w = _walk_forward_cw(target, k, st_days, st_e, st_ep, None)
    if w is None:
        raise SystemExit("naive engine: fewer than 14 trailing scored days for the band")
    print(f"[predict] naive engine at k={k}: per-block band w mean {w.mean():.2f} "
          f"[{w.min():.2f}..{w.max():.2f}] ({len(st_days)} trailing scored days)")
    w_arr = w.reindex(pd.Index(idx_t.tz_convert(LA_TZ).hour + 1)).to_numpy()
    est = pd.DataFrame({"p10": nw_t - w_arr, "p50": nw_t, "p90": nw_t + w_arr}, index=idx_t)
    return _emit_forecast(est, node, target, out_dir, f"naive-weekly@{today_la}")


def _emit_forecast(est: pd.DataFrame, node: str, target: date, out_dir: Path,
                   model_gen: str) -> pd.DataFrame:
    pt = est.index.tz_convert(LA_TZ)
    # Raw arrays, not Series: a Series would be realigned against the string
    # index (pandas parses the labels back to timestamps), scrambling rows.
    table = pd.DataFrame(
        {
            "he_pt": np.asarray(pt.hour + 1),
            "p10": est["p10"].round(2).to_numpy(),
            "p50": est["p50"].round(2).to_numpy(),
            "p90": est["p90"].round(2).to_numpy(),
        },
        index=pt.strftime("%Y-%m-%d %H:%M"),
    )
    table.index.name = "interval_start_pt"

    print(f"\nCAISO DAM {node} estimate for {target} ($/MWh) [{model_gen}]\n")
    print(table.to_string())
    onpeak = table["p50"][(table["he_pt"] >= 7) & (table["he_pt"] <= 22)]
    print(f"\nDaily avg P50 {table['p50'].mean():.2f} | on-peak (HE7-22) P50 {onpeak.mean():.2f}")

    out_dir.mkdir(parents=True, exist_ok=True)
    # Issue provenance: evaluate uses these to keep scorecard.csv live-issued
    # only (re-issues under newer models go to the comparison table instead).
    table["issued_at_utc"] = pd.Timestamp.now(tz="UTC").isoformat()
    table["model_gen"] = model_gen
    stem = f"dam_{node}_{target}"
    csv_path = out_dir / f"{stem}.csv"
    # A forecast issued before the 10:00 PT D-1 bid deadline is the scorecard's
    # evidence and must never be overwritten by a later re-run.
    deadline = pd.Timestamp(f"{target - timedelta(days=1)} 10:00", tz=LA_TZ)
    if csv_path.exists():
        try:
            prev_issued = pd.Timestamp(pd.read_csv(csv_path)["issued_at_utc"].iloc[0])
        except Exception:  # noqa: BLE001 - unreadable/legacy file: keep it too
            prev_issued = None
        if prev_issued is None or prev_issued <= deadline:
            stem = f"{stem}.reissue-{pd.Timestamp.now(tz='UTC'):%Y%m%dT%H%M}Z"
            csv_path = out_dir / f"{stem}.csv"
            print(f"[predict] existing forecast for {target} was issued "
                  f"pre-deadline; preserving it, writing this run to {csv_path}")
    table.to_csv(csv_path)

    png_path = out_dir / f"{stem}.png"
    _plot_curve(table, node, target, png_path)
    print(f"[predict] saved {csv_path} and {png_path}")
    return table


def cmd_predict(args) -> None:
    model_dir, out_dir = Path(args.model_dir), Path(args.out_dir)
    path = model_dir / f"dam_{args.node}.joblib"
    if not path.exists():
        raise SystemExit(f"No trained model at {path}. Run `train` first.")
    bundles = {"near": joblib.load(path)}
    far_path = model_dir / f"dam_{args.node}_far.joblib"
    if far_path.exists():
        bundles["far"] = joblib.load(far_path)

    if args.date:
        target = date.fromisoformat(args.date)
    else:
        target = (pd.Timestamp.now(tz=LA_TZ) + pd.Timedelta(days=1)).date()

    # Engine routing (pre-registered rule, decided by backtest -> routing.json):
    # k=1 always ships the near model; for k>=2 auto follows the routing table.
    k = max((target - pd.Timestamp.now(tz=LA_TZ).date()).days, 1)
    engine = args.engine
    if engine == "auto":
        rp = Path("routing.json")
        if rp.exists() and k >= 2:
            routing = json.loads(rp.read_text()).get("routing", {})
            engine = "naive" if routing.get(str(min(k, 7))) == "naive" else "model"
            print(f"[predict] routing.json: k={k} -> {engine}")
        else:
            engine = "model"
    if engine == "naive":
        predict_naive(target, out_dir, Path(args.data_dir), args.node)
    else:
        predict_date(bundles, target, out_dir, Path(args.data_dir))
