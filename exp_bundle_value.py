#!/usr/bin/env python3
"""One-off exhibit (not part of the pipeline): hour-shape value of the bundle
upgrade in battery dollars.

Old ERA5-trained near bundle (models/era5_baseline/) vs current bundle, same
LP, same k=1 OOS days, both scored on the inputs they actually serve with
(seam frames), both under the identical walk-forward recentering layer so the
comparison isolates hour-shape quality (item-1 algebra: the level component
is worth ~c(1-rte) $/MWh-charged, negligible).

Byte-honesty: the old bundle's 36 features are a strict subset of the current
seam near-frame and every builder it needs is unchanged since it was trained,
so its predictions here are identical to a replay in its own era.

  python exp_bundle_value.py
"""
from pathlib import Path

import joblib
import numpy as np
import pandas as pd

import caiso_dam_estimator as est
from battery_sim import optimize_day, settle

BAT = dict(power=100.0, energy=400.0, rte=0.86, cycles=1.0, deg=3.0, soc0=0.5)


def main() -> None:
    data_dir = Path("data")
    old_b = joblib.load("models/era5_baseline/dam_TH_SP15_GEN-APND.joblib")
    new_b = joblib.load("models/dam_TH_SP15_GEN-APND.joblib")

    lmp = est.load_cache(data_dir / "lmp_TH_SP15_GEN-APND.csv")
    wxp = est.load_cache(data_dir / "weather_prevrun.csv")
    gas = est.load_cache(data_dir / "gas_socal_citygate.csv")
    ghg = est.load_cache(data_dir / "ghg_allowance.csv")
    load_fc = est.load_cache(data_dir / "load_fc_2da.csv")
    ren_fc = est.load_cache(data_dir / "ren_fc_dam_SP15.csv")
    outages = est.load_cache(data_dir / "outages_daily.csv")

    X = est.build_features(est.select_issue_vintage(wxp, 1))
    X = X.join(est.build_lag_features(lmp, X.index))
    X = X.join(est.build_fuel_features(gas["gas"], ghg["ghg"], X.index))
    X = X.join(est.build_iso_features(load_fc["load_fc"], ren_fc["solar_fc"],
                                      ren_fc["wind_fc"], X.index))
    X = X.join(est.build_outage_features(outages, X.index, horizon_days=1))
    ds = X.join(lmp["lmp"], how="inner").dropna(subset=new_b["features"] + ["lmp"])

    # Same k=1 OOS window the headline sim used.
    day = pd.Index(ds.index.tz_convert(est.LA_TZ).date)
    train_end = pd.Timestamp(new_b["train_end"]).date()
    sub = ds[(day > train_end) & (day >= pd.Timestamp("2026-03-01").date())
             & (day <= pd.Timestamp("2026-07-04").date())]

    print(f"[exp] {sub['lmp'].groupby(pd.Index(sub.index.tz_convert(est.LA_TZ).date)).size().shape[0]} "
          f"OOS days, identical for both bundles (seam inputs, identical walk-forward layer)")
    out = {}
    for name, b in (("old (era5-trained)", old_b), ("new (fcst-trained)", new_b)):
        raw = est.estimate_for_frame(b, sub, widen=0.0)
        adj = est.apply_walk_forward(raw, sub["lmp"], 1,
                                     float(b.get("conformal_widen", 0.0)))
        mae = float((sub["lmp"] - adj["p50"]).abs().mean())
        rev = 0.0
        gdays = pd.Index(adj.index.tz_convert(est.LA_TZ).date)
        for d in sorted(set(gdays)):
            m = gdays == d
            c, dd = optimize_day(adj.loc[m, "p50"].to_numpy(), **BAT)
            rev += settle(c, dd, sub.loc[m, "lmp"].to_numpy(), BAT["deg"])
        n = len(set(gdays))
        kwyr = rev / n / BAT["power"] * 365.0 / 1000.0
        out[name] = (mae, rev, kwyr, n)
        print(f"[exp] {name:<20} MAE {mae:5.2f} | revenue ${rev:,.0f} over {n} days "
              f"| {kwyr:.2f} $/kW-yr")
    (mo, ro, ko, _), (mn, rn, kn, n) = out.values()
    print(f"[exp] bundle upgrade: MAE {mo:.2f} -> {mn:.2f} ({mn - mo:+.2f}) | "
          f"revenue {ko:.2f} -> {kn:.2f} $/kW-yr ({kn - ko:+.2f}, "
          f"${(rn - ro) / n * 365:,.0f}/yr on 100 MW)")


if __name__ == "__main__":
    main()
