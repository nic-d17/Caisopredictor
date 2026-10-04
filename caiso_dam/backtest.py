"""The offline evaluation commands, which make no network calls: `backtest` (every horizon over the
trailing window, with masking and walk-forward spot-checks; it writes `routing.json` in the working
directory), `compare` (the baseline bundle in `models/era5_baseline/` against the current near
bundle) and `replay` (a date range at one horizon, to CSV)."""

from __future__ import annotations

import json
from datetime import date, timedelta
from pathlib import Path

import joblib
import numpy as np
import pandas as pd

from caiso_dam.config import (
    LA_TZ, WEATHER_FEATURES, CALENDAR_FEATURES, LAG_FEATURES, OUTAGE_FEATURES, ISSUE_PRICE_FEATURES,
)
from caiso_dam.cache import _load_cache
from caiso_dam.vintage import select_issue_vintage
from caiso_dam.features import (
    build_outage_features, build_features, build_lag_features, build_issue_lag_features,
    build_iso_features, build_fuel_features,
)
from caiso_dam.walkforward import (
    estimate_for_frame, _walk_forward_cw, _walk_forward_state, apply_walk_forward,
)
from caiso_dam.guards import assert_day_ahead_safe
from caiso_dam.plotting import _plot_curve


def cmd_backtest(args) -> None:
    """Horizon-stratified backtest: simulate issuing at k=1..7 for each of the
    last N delivery days with issue-time feature masking and the same bundle
    selection predict uses. Weather follows --weather-source: seam-vintage
    forecast weather per horizon (default, honest) or ERA5 hindsight."""
    data_dir, model_dir = Path(args.data_dir), Path(args.model_dir)
    near = joblib.load(model_dir / f"dam_{args.node}.joblib")
    far = joblib.load(model_dir / f"dam_{args.node}_far.joblib")
    lmp = _load_cache(data_dir / f"lmp_{args.node}.csv")
    gas = _load_cache(data_dir / "gas_socal_citygate.csv")
    ghg = _load_cache(data_dir / "ghg_allowance.csv")
    load_fc = _load_cache(data_dir / "load_fc_2da.csv")
    ren_fc = _load_cache(data_dir / "ren_fc_dam_SP15.csv")
    if any(x is None for x in (lmp, gas, ghg, load_fc, ren_fc)):
        raise SystemExit("Missing caches. Run `fetch` first.")
    fcst_mode = args.weather_source == "fcst"
    if fcst_mode:
        wxp = _load_cache(data_dir / "weather_prevrun.csv")
        if wxp is None:
            raise SystemExit("Missing weather_prevrun.csv. Run `fetch` first.")
        wx_for_k = {k: select_issue_vintage(wxp, k) for k in range(1, 8)}
    else:
        wx = _load_cache(data_dir / "weather_history.csv")
        if wx is None:
            raise SystemExit("Missing weather_history.csv. Run `fetch` first.")
        wx_for_k = {k: wx for k in range(1, 8)}

    # Near-feature frame exactly as trained; its price-derived features are
    # >= 24h-shifted, i.e. issue-legal at k=1 by construction.
    X = build_features(wx_for_k[1])
    X = X.join(build_lag_features(lmp, X.index))
    X = X.join(build_fuel_features(gas["gas"], ghg["ghg"], X.index))
    X = X.join(build_iso_features(load_fc["load_fc"], ren_fc["solar_fc"], ren_fc["wind_fc"], X.index))
    outages = _load_cache(data_dir / "outages_daily.csv")
    if outages is None:
        raise SystemExit("Missing outages_daily.csv. Run `fetch` first.")
    X = X.join(build_outage_features(outages, X.index, horizon_days=1))
    ds = X.join(lmp["lmp"], how="inner").dropna(subset=near["features"] + ["lmp"])

    la_dates = pd.Index(ds.index.tz_convert(LA_TZ).date)
    # Extended lead-in: the walk-forward layer needs trailing scored days
    # before the first reported one (14 for recentering, 30 for the band).
    days_ext = sorted(set(la_dates))[-(args.days + 35):]
    days = days_ext[-args.days:]
    window = ds[la_dates.isin(days_ext)]
    # The near P50 trained through (dataset max - val_days); rows after that
    # cutoff are out-of-sample for both bundles.
    oos_start = (ds.index.max() - pd.Timedelta(days=90)).date()

    rng = np.random.default_rng(0)
    spot_days = {k: rng.choice(len(days), size=min(10, len(days)), replace=False)
                 for k in range(1, 8)}

    print(f"[backtest] {len(days)} delivery days {days[0]} -> {days[-1]}, horizons k=1..7")
    if fcst_mode:
        print("[backtest] weather: seam-vintage forecast weather per horizon "
              "(issue-available model runs; honest on weather AND price availability)")
    else:
        print("[backtest] NOTE: weather features are ERA5 hindsight; far-horizon rows are "
              "upper bounds on weather quality but honest on price availability")
    print(f"[backtest] NOTE: k=2 scores as far-bundle under the morning-of-issue "
          f"convention (its near-only sources publish the evening before at best)")
    print(f"[backtest] far-bundle pooled validation: "
          f"MAE {far['metrics']['mae_p50']:.2f} | RMSE {far['metrics']['rmse_p50']:.2f} | "
          f"coverage {far['metrics']['band_coverage_p10_p90']:.0%} | "
          f"bias {far['metrics']['bias_p50']:+.2f} | widen {far['conformal_widen']:+.2f}\n")

    print(f"{'':>15}{'--- before (static conformal) ---':<34}{'--- after (recentered) ---':<28}naives (OOS-90)")
    header = (f"{'k':>2} {'bndl':<5} {'rows':>5} "
              f"{'MAE':>6} {'bias':>6} {'cover':>5} | {'MAE':>6} {'bias':>6} {'cover':>5} | "
              f"{'nRec':>6} {'nWk':>6} {'margin':>7}")
    print(header)
    results = {}
    for k in range(1, 8):
        if k == 1:
            rows = window
            bundle = near
        else:
            Fk = build_issue_lag_features(lmp, window.index, horizon_days=k)
            Xk = build_features(wx_for_k[k]).reindex(window.index)
            rows = Xk[WEATHER_FEATURES + CALENDAR_FEATURES].assign(lmp=window["lmp"]).join(Fk)
            rows = rows.join(build_outage_features(outages, rows.index, horizon_days=k))
            rows = rows.dropna(subset=far["features"] + ["lmp"])
            bundle = far

        # Horizon-aware guard + masking spot-checks: recompute sampled days'
        # features from a hard-truncated cache and require exact agreement.
        for di in spot_days[k]:
            T = days[di]
            issue = T - timedelta(days=k)
            boundary = pd.Timestamp(f"{issue + timedelta(days=1)}", tz=LA_TZ)
            lmp_trunc = lmp[lmp.index < boundary]
            assert_day_ahead_safe(T, issue=issue, lmp=lmp_trunc)
            day_idx = rows.index[pd.Index(rows.index.tz_convert(LA_TZ).date) == T]
            if not len(day_idx):
                continue
            if k == 1:
                ref = build_lag_features(lmp_trunc, day_idx)
                cols = [c for c in LAG_FEATURES if c in near["features"]]
            else:
                ref = build_issue_lag_features(lmp_trunc, day_idx, horizon_days=k)
                cols = ISSUE_PRICE_FEATURES
            got = rows.loc[day_idx, cols]
            if not np.allclose(got.to_numpy(), ref[cols].to_numpy(), equal_nan=True):
                raise AssertionError(
                    f"backtest masking violation at k={k}, target {T}: features from "
                    f"full history differ from issue-truncated recomputation"
                )

        y_ser = rows["lmp"]
        base_widen = float(bundle.get("conformal_widen", 0.0))
        raw = estimate_for_frame(bundle, rows, widen=0.0)
        before = estimate_for_frame(bundle, rows)
        after = apply_walk_forward(raw, y_ser, k, base_widen)

        # Two naive baselines, both issue-legal, same lag_recent arithmetic:
        # naive_recent = day T-k (freshest published), naive_weekly = day T-7
        # (weekday-matched; identical to naive_recent at k=7).
        n_rec = build_issue_lag_features(lmp, rows.index, horizon_days=k)["lag_recent"]
        n_wk = build_issue_lag_features(lmp, rows.index, horizon_days=7)["lag_recent"]
        n_raw = pd.DataFrame({"p10": n_wk, "p50": n_wk, "p90": n_wk}, index=rows.index)
        n_eng = apply_walk_forward(n_raw, y_ser, k, 0.0, recenter=False)  # naive engine: band only

        # Walk-forward truncation proof: rebuild the layer with all future
        # days removed and require identical (c, w) at sampled targets.
        for T in [days[i] for i in spot_days[k][:5]]:
            cutoff = T - timedelta(days=k)
            keep = pd.Index(rows.index.tz_convert(LA_TZ).date) <= cutoff
            if keep.sum() < 24:
                continue
            st = _walk_forward_state(raw[keep], y_ser[keep], k, base_widen)
            c_t, w_t = _walk_forward_cw(T, k, st[0], st[1], st[2], base_widen)
            day_m = pd.Index(rows.index.tz_convert(LA_TZ).date) == T
            if not day_m.any():
                continue
            he_day = pd.Index(rows.index.tz_convert(LA_TZ).hour + 1)[day_m]
            c_full = after.loc[day_m, "c"].to_numpy()
            w_full = after.loc[day_m, "w"].to_numpy()
            if not (np.allclose(c_t.reindex(he_day).to_numpy(), c_full)
                    and np.allclose(w_t.reindex(he_day).to_numpy(), w_full)):
                raise AssertionError(
                    f"walk-forward violation at k={k}, target {T}: truncated recomputation "
                    f"of per-hour (c, w) differs from the full run"
                )

        y = y_ser.to_numpy()
        day_arr = pd.Index(rows.index.tz_convert(LA_TZ).date)
        rep = day_arr.isin(days) & (day_arr >= oos_start)
        res = {"n": int(rep.sum())}
        for tag, ee in (("before", before), ("after", after), ("neng", n_eng)):
            yy, e = y[rep], ee[rep]
            res[tag] = {"mae": float(np.mean(np.abs(yy - e["p50"]))),
                        "bias": float(np.mean(e["p50"] - yy)),
                        "cover": float(np.mean((yy >= e["p10"]) & (yy <= e["p90"])))}
        for tag, nn in (("n_rec", n_rec.to_numpy()), ("n_wk", n_wk.to_numpy())):
            ok = rep & ~np.isnan(nn)
            res[tag] = {"mae": float(np.mean(np.abs(y[ok] - nn[ok]))),
                        "bias": float(np.mean(nn[ok] - y[ok]))}
        res["best_naive"] = min(res["n_rec"]["mae"], res["n_wk"]["mae"])
        res["margin"] = res["best_naive"] - res["after"]["mae"]
        results[k] = res
        b, aft = res["before"], res["after"]
        print(f"{k:>2} {'near' if k == 1 else 'far':<5} {res['n']:>5} "
              f"{b['mae']:>6.2f} {b['bias']:>+6.2f} {b['cover']:>5.0%} | "
              f"{aft['mae']:>6.2f} {aft['bias']:>+6.2f} {aft['cover']:>5.0%} | "
              f"{res['n_rec']['mae']:>6.2f} {res['n_wk']['mae']:>6.2f} {res['margin']:>+7.2f}")

    print("\n[backtest] masking + walk-forward spot-checks passed at every horizon")

    # Pre-registered routing rule, applied mechanically: for k in 2..7 the
    # recentered model ships only where it beats best_naive by >= 0.3 MAE with
    # coverage in [70, 95]; otherwise the naive engine ships. k=1 stays near.
    routing = {"1": "model-near"}
    for k in range(2, 8):
        r = results[k]
        ok = r["margin"] >= 0.3 and 0.70 <= r["after"]["cover"] <= 0.95
        routing[str(k)] = "model-far" if ok else "naive"
        why = (f"margin {r['margin']:+.2f} vs best_naive {r['best_naive']:.2f}, "
               f"coverage {r['after']['cover']:.0%}; naive-engine coverage {r['neng']['cover']:.0%}")
        print(f"[routing] k={k}: {routing[str(k)]:<9} ({why})")
    routing_path = Path("routing.json")
    routing_path.write_text(json.dumps(
        {"routing": routing, "rule": "model-far iff margin>=0.3 and cover in [0.70,0.95]",
         "decided_at": str(pd.Timestamp.now(tz='UTC')), "window_days": args.days}, indent=2))
    print(f"[routing] wrote {routing_path}")

    # Horizon curve artifact: recentered model vs best naive OOS MAE by k.
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    ks = list(range(1, 8))
    fig, ax = plt.subplots(figsize=(7, 4))
    ax.plot(ks, [results[k]["after"]["mae"] for k in ks], marker="o", lw=2,
            label="model (recentered)")
    ax.plot(ks, [results[k]["before"]["mae"] for k in ks], marker="o", lw=1, alpha=0.4,
            label="model (before)")
    ax.plot(ks, [results[k]["best_naive"] for k in ks], marker="s", lw=1.5,
            ls="--", color="gray", label="best naive (recent vs weekly)")
    ax.set_xlabel("issue horizon k (days)"); ax.set_ylabel("OOS-90 MAE ($/MWh)")
    ax.set_title(f"CAISO DAM {args.node} - forecast skill by horizon")
    ax.grid(alpha=0.3); ax.legend()
    fig.tight_layout()
    png = Path(args.out_dir) / "horizon_curve.png"
    png.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(png, dpi=150)
    plt.close(fig)
    print(f"[backtest] horizon curve -> {png}")

    k1, k1b = results[1]["after"]["mae"], results[1]["after"]["bias"]
    gates = [
        (f"recentered k=1 MAE {k1:.2f} within 0.05 of 4.13", abs(k1 - 4.13) <= 0.05),
        (f"recentered k=1 |bias| {abs(k1b):.2f} < 1", abs(k1b) < 1.0),
    ]
    for name, ok in gates:
        print(f"[gates] {'PASS' if ok else 'FAIL'}: {name}")


def cmd_compare(args) -> None:
    """Fair old-vs-new near-bundle comparison on seam-vintage inputs.

    Both bundles are scored on seam(lead-1/2) frames because that is what the
    near bundle now trains on AND what serve provides - the ERA5-trained
    baseline is simply evaluated under the same serve conditions it would face
    live. (An earlier rationale called the seam 'a vintage neither trained
    on'; that predates the amended design in which near training moved to the
    seam.) The baseline bundle comes from models/era5_baseline/.
    """
    data_dir, model_dir = Path(args.data_dir), Path(args.model_dir)
    base_path = model_dir / "era5_baseline" / f"dam_{args.node}.joblib"
    if not base_path.exists():
        raise SystemExit(f"No baseline bundle at {base_path}.")
    old_b = joblib.load(base_path)
    new_b = joblib.load(model_dir / f"dam_{args.node}.joblib")

    lmp = _load_cache(data_dir / f"lmp_{args.node}.csv")
    gas = _load_cache(data_dir / "gas_socal_citygate.csv")
    ghg = _load_cache(data_dir / "ghg_allowance.csv")
    load_fc = _load_cache(data_dir / "load_fc_2da.csv")
    ren_fc = _load_cache(data_dir / "ren_fc_dam_SP15.csv")
    wxp = _load_cache(data_dir / "weather_prevrun.csv")
    wx_era5 = _load_cache(data_dir / "weather_history.csv")
    out_cache = _load_cache(data_dir / "outages_daily.csv")

    def near_ds(wx, features):
        X = build_features(wx)
        X = X.join(build_lag_features(lmp, X.index))
        X = X.join(build_fuel_features(gas["gas"], ghg["ghg"], X.index))
        X = X.join(build_iso_features(load_fc["load_fc"], ren_fc["solar_fc"],
                                      ren_fc["wind_fc"], X.index))
        if out_cache is not None and any(f in features for f in OUTAGE_FEATURES):
            X = X.join(build_outage_features(out_cache, X.index, horizon_days=1))
        return X.join(lmp["lmp"], how="inner").dropna(subset=features + ["lmp"])

    def score(bundle, ds):
        va = ds[ds.index > ds.index.max() - pd.Timedelta(days=args.val_days)]
        est = estimate_for_frame(bundle, va)
        y = va["lmp"].to_numpy()
        return {"mae": float(np.mean(np.abs(y - est["p50"]))),
                "rmse": float(np.sqrt(np.mean((y - est["p50"]) ** 2))),
                "bias": float(np.mean(est["p50"] - y)),
                "cover": float(np.mean((y >= est["p10"]) & (y <= est["p90"]))),
                "win": f"{va.index.min():%Y-%m-%d}..{va.index.max():%Y-%m-%d}", "n": len(va)}

    ds_seam = near_ds(select_issue_vintage(wxp, 1), new_b["features"])
    ds_era5 = near_ds(wx_era5, old_b["features"])
    end = min(ds_seam.index.max(), ds_era5.index.max())
    r_os = score(old_b, ds_seam[ds_seam.index <= end])
    r_ns = score(new_b, ds_seam[ds_seam.index <= end])
    r_oe = score(old_b, ds_era5[ds_era5.index <= end])

    print(f"[compare] holdout {r_ns['win']} ({r_ns['n']} rows), seam inputs = serve vintage")
    print(f"{'config':<40}{'MAE':>7}{'RMSE':>7}{'bias':>8}{'cover':>7}")
    for name, r in (("OLD era5-trained  @ seam inputs", r_os),
                    ("NEW fcst-trained  @ seam inputs", r_ns),
                    ("OLD era5-trained  @ ERA5 inputs (ref)", r_oe)):
        print(f"{name:<40}{r['mae']:>7.2f}{r['rmse']:>7.2f}{r['bias']:>+8.2f}{r['cover']:>7.0%}")
    print(f"[compare] hindsight delta (old @ seam minus old @ ERA5): "
          f"{r_os['mae'] - r_oe['mae']:+.2f} $/MWh MAE")
    d_new, d_old = abs(r_ns["cover"] - 0.80), abs(r_os["cover"] - 0.80)
    for name, ok in (
        (f"new beats old on MAE under seam inputs ({r_ns['mae']:.2f} vs {r_os['mae']:.2f})",
         r_ns["mae"] < r_os["mae"]),
        (f"coverage distance to nominal 80% (new {d_new:.0%} vs old {d_old:.0%})", d_new <= d_old),
        (f"new coverage {r_ns['cover']:.0%} in [70%, 95%]", 0.70 <= r_ns["cover"] <= 0.95),
    ):
        print(f"[gates] {'PASS' if ok else 'FAIL'}: {name}")


def cmd_replay(args) -> None:
    """Replay a historical window at horizon k: per-hour P10/P50/P90 vs actual
    with issue-time feature masking, honesty-labeled in/out-of-sample. Output
    goes to its own CSV; scorecard.csv stays live-issued forecasts only."""
    data_dir, model_dir, out_dir = Path(args.data_dir), Path(args.model_dir), Path(args.out_dir)
    start, end = date.fromisoformat(args.start), date.fromisoformat(args.end)
    k = args.k
    if k < 1 or k > 7:
        raise SystemExit("replay supports --k 1..7")

    near = joblib.load(model_dir / f"dam_{args.node}.joblib")
    far_path = model_dir / f"dam_{args.node}_far.joblib"
    far = joblib.load(far_path) if far_path.exists() else None
    bundle = near if k == 1 else far
    if bundle is None:
        raise SystemExit(f"No far bundle for k={k}. Run `train` first.")
    if bundle.get("train_end"):
        train_end = pd.Timestamp(bundle["train_end"]).date()
    else:
        # Older bundles: the P50 trained through cutoff = val_start - 1h. A day
        # counts as in-sample if ANY of its PT hours was trained on.
        cutoff = pd.Timestamp(bundle["metrics"]["val_start"]) - pd.Timedelta(hours=1)
        train_end = cutoff.tz_convert(LA_TZ).date()

    lmp = _load_cache(data_dir / f"lmp_{args.node}.csv")
    gas = _load_cache(data_dir / "gas_socal_citygate.csv")
    ghg = _load_cache(data_dir / "ghg_allowance.csv")
    load_fc = _load_cache(data_dir / "load_fc_2da.csv")
    ren_fc = _load_cache(data_dir / "ren_fc_dam_SP15.csv")
    if any(x is None for x in (lmp, gas, ghg, load_fc, ren_fc)):
        raise SystemExit("Missing caches. Run `fetch` first.")
    if args.weather_source == "fcst":
        wxp = _load_cache(data_dir / "weather_prevrun.csv")
        if wxp is None:
            raise SystemExit("Missing weather_prevrun.csv. Run `fetch` first.")
        wx = select_issue_vintage(wxp, k)
        print("[replay] weather: seam-vintage forecast weather (issue-available runs)")
    else:
        wx = _load_cache(data_dir / "weather_history.csv")
        if wx is None:
            raise SystemExit("Missing weather_history.csv. Run `fetch` first.")
        print("[replay] CAVEAT: weather features are hindsight ERA5 reanalysis, not the "
              "forecast vintage a real issue would have had")

    X = build_features(wx)
    if k == 1:
        X = X.join(build_lag_features(lmp, X.index))
        X = X.join(build_fuel_features(gas["gas"], ghg["ghg"], X.index))
        X = X.join(build_iso_features(load_fc["load_fc"], ren_fc["solar_fc"],
                                      ren_fc["wind_fc"], X.index))
    else:
        X = X.join(build_issue_lag_features(lmp, X.index, horizon_days=k))
    outages = _load_cache(data_dir / "outages_daily.csv")
    if outages is not None and any(f in bundle["features"] for f in OUTAGE_FEATURES):
        X = X.join(build_outage_features(outages, X.index, horizon_days=k))
    ds = X.join(lmp["lmp"], how="inner").dropna(subset=bundle["features"] + ["lmp"])

    la_dates = pd.Index(ds.index.tz_convert(LA_TZ).date)
    rows = ds[(la_dates >= start) & (la_dates <= end)]
    if rows.empty:
        raise SystemExit(f"No complete feature rows in [{start}, {end}]. Caches cover "
                         f"{ds.index.min():%Y-%m-%d}..{ds.index.max():%Y-%m-%d} after warmup.")

    raw = estimate_for_frame(bundle, rows, widen=0.0)
    before = estimate_for_frame(bundle, rows)
    est = apply_walk_forward(raw, rows["lmp"], k, float(bundle.get("conformal_widen", 0.0)))
    naive = build_issue_lag_features(lmp, rows.index, horizon_days=k)["lag_recent"]
    naive_wk = build_issue_lag_features(lmp, rows.index, horizon_days=7)["lag_recent"]
    pt = rows.index.tz_convert(LA_TZ)
    out = pd.DataFrame({
        "date": pt.strftime("%Y-%m-%d"),
        "he_pt": np.asarray(pt.hour + 1),
        "p10": est["p10"].round(2).to_numpy(),
        "p50": est["p50"].round(2).to_numpy(),
        "p90": est["p90"].round(2).to_numpy(),
        "p50_before": before["p50"].round(2).to_numpy(),
        "actual": rows["lmp"].to_numpy(),
        "naive": naive.round(2).to_numpy(),
        "naive_weekly": naive_wk.round(2).to_numpy(),
        "in_sample": np.array([d <= train_end for d in pt.date], dtype=int),
    })
    csv_path = out_dir / f"replay_k{k}_{start}_{end}.csv"
    out_dir.mkdir(parents=True, exist_ok=True)
    out.to_csv(csv_path, index=False)

    def _summary(sub: pd.DataFrame, label: str) -> None:
        if sub.empty:
            print(f"[replay] {label}: no rows")
            return
        err = sub["actual"] - sub["p50"]
        berr = sub["actual"] - sub["p50_before"]
        n_mae = (sub["actual"] - sub["naive"]).abs().mean()
        nw_mae = (sub["actual"] - sub["naive_weekly"]).abs().mean()
        cover = ((sub["actual"] >= sub["p10"]) & (sub["actual"] <= sub["p90"])).mean()
        print(f"[replay] {label}: {len(sub):,} rows, {sub['date'].nunique()} days | "
              f"MAE {err.abs().mean():.2f} (before recentering {berr.abs().mean():.2f}) | "
              f"RMSE {np.sqrt((err ** 2).mean()):.2f} | bias {(-err).mean():+.2f} | "
              f"coverage {cover:.0%} | best_naive MAE {min(n_mae, nw_mae):.2f} "
              f"(recent {n_mae:.2f} / weekly {nw_mae:.2f})")

    print(f"[replay] k={k} ({'near' if k == 1 else 'far'} bundle), train_end {train_end}")
    _summary(out[out["in_sample"] == 1], "in-sample    ")
    _summary(out[out["in_sample"] == 0], "out-of-sample")

    daily = out.assign(abs_err=(out["actual"] - out["p50"]).abs()).groupby("date").agg(
        mae=("abs_err", "mean"), in_sample=("in_sample", "max"))
    worst = daily.sort_values("mae", ascending=False).head(5)
    print("[replay] worst 5 days by MAE:")
    for d, r in worst.iterrows():
        print(f"  {d}  MAE {r['mae']:6.2f}  {'in-sample' if r['in_sample'] else 'OOS'}")

    if args.plot_date:
        pd_ = args.plot_date
        day = out[out["date"] == pd_]
        if day.empty:
            raise SystemExit(f"--plot-date {pd_} not inside the replayed range")
        png = out_dir / f"replay_k{k}_{args.node}_{pd_}.png"
        _plot_curve(day.reset_index(drop=True), args.node, pd_, png,
                    actual=day["actual"].to_numpy())
        print(f"[replay] plotted {pd_} -> {png}")
    print(f"[replay] wrote {csv_path} ({len(out):,} rows); scorecard.csv untouched")
