#!/usr/bin/env python3
"""Battery arbitrage simulation: pricing the DAM forecast in dollars.

Consumes post-calibration replay output from caiso_dam_estimator (recentered
quantiles; the replay engine matches --engine auto routing at k=1 and k=3,
which both ship the model). Commit-then-settle discipline: each day's
schedule is committed on the forecast alone, then settled on actual prices.

SCOPE LIMITATION: DA energy arbitrage only - no ancillary services, no
real-time market, no capacity revenue. Results are a floor on real storage
revenue and a clean measure of forecast value, not a full revenue model.

Commands
  selftest   LP sanity on synthetic prices (no data needed).
  run        Commit-then-settle sim over replay CSVs; writes RESULTS inputs.
  tb4        Monthly TB4 spread exhibit from the LMP cache.

Typical usage
  python battery_sim.py selftest
  python battery_sim.py run --replay-k1 forecasts/replay_k1_A_B.csv \
                            --replay-k3 forecasts/replay_k3_A_B.csv
  python battery_sim.py tb4
"""
from __future__ import annotations

import argparse
import sys
from datetime import date
from pathlib import Path

import numpy as np
import pandas as pd
from scipy.optimize import linprog

from caiso_dam_estimator import LA_TZ, load_cache

FEAS_TOL = 1e-5


# ---------------------------------------------------------------------------
# Daily dispatch LP
# ---------------------------------------------------------------------------

def optimize_day(prices: np.ndarray, power: float, energy: float, rte: float,
                 cycles: float, deg: float, soc0: float) -> tuple[np.ndarray, np.ndarray]:
    """One delivery day's dispatch (hourly, T=23/24/25 on DST days).

    Variables charge_t, discharge_t in [0, power]; SoC recursion
    s_t = s_{t-1} + sqrt(rte)*c_t - d_t/sqrt(rte), 0 <= s_t <= energy;
    daily throughput sum(d) <= cycles*energy; terminal s_T = s_0.
    Objective: max sum(p_t*(d_t - c_t)) - deg*sum(d_t).
    """
    T = len(prices)
    sq = float(np.sqrt(rte))
    s0 = soc0 * energy
    L = np.tril(np.ones((T, T)))
    a_soc = np.hstack([sq * L, -L / sq])            # s_t - s0 as linear map
    a_ub = np.vstack([
        a_soc,                                       # s_t <= energy
        -a_soc,                                      # s_t >= 0
        np.hstack([np.zeros(T), np.ones(T)])[None],  # throughput cap
    ])
    b_ub = np.concatenate([
        np.full(T, energy - s0), np.full(T, s0), [cycles * energy],
    ])
    a_eq = np.hstack([np.full(T, sq), np.full(T, -1.0 / sq)])[None]
    res = linprog(
        np.concatenate([prices, -(prices - deg)]),   # minimize => max revenue
        A_ub=a_ub, b_ub=b_ub, A_eq=a_eq, b_eq=[0.0],
        bounds=[(0.0, power)] * (2 * T), method="highs",
    )
    if res.status != 0:
        raise RuntimeError(f"LP not optimal (status {res.status}: {res.message})")
    c, d = res.x[:T], res.x[T:]

    # Fail loudly on any infeasibility in the returned solution.
    soc = s0 + np.cumsum(sq * c - d / sq)
    assert soc.min() >= -FEAS_TOL and soc.max() <= energy + FEAS_TOL, "SoC bounds violated"
    assert abs(soc[-1] - s0) <= FEAS_TOL * max(energy, 1.0), "terminal SoC violated"
    assert d.sum() <= cycles * energy + FEAS_TOL, "throughput cap violated"
    assert c.min() >= -FEAS_TOL and d.min() >= -FEAS_TOL, "negative dispatch"
    assert c.max() <= power + FEAS_TOL and d.max() <= power + FEAS_TOL, "power bound violated"
    return c, d


def settle(c: np.ndarray, d: np.ndarray, actual: np.ndarray, deg: float) -> float:
    """Revenue of a committed schedule at actual prices ($)."""
    return float(np.sum(actual * (d - c)) - deg * np.sum(d))


# ---------------------------------------------------------------------------
# Commit-then-settle simulation
# ---------------------------------------------------------------------------

def _assert_recentered(df: pd.DataFrame, path: str) -> None:
    """Item-0 input guard: only post-calibration replay output is accepted."""
    missing = [c for c in ("p50", "p50_before", "naive_weekly", "actual", "in_sample")
               if c not in df.columns]
    if missing:
        raise SystemExit(
            f"{path} lacks recentering metadata (missing {missing}). Regenerate with the "
            f"current replay (post-calibration) instead of using stale forecasts."
        )


def run_sim(replay: pd.DataFrame, bat: dict, price_col: str = "p50") -> pd.DataFrame:
    """Per-day commit-then-settle with perfect/model/naive benchmarks."""
    rows = []
    for day, g in replay.groupby("date", sort=True):
        act = g["actual"].to_numpy(dtype=float)
        rec = {"date": day, "in_sample": int(g["in_sample"].max()), "hours": len(g)}
        for name, series in (("perfect", act),
                             ("model", g[price_col].to_numpy(dtype=float)),
                             ("naive", g["naive_weekly"].to_numpy(dtype=float))):
            if np.isnan(series).any():
                rec[name] = np.nan
                continue
            c, d = optimize_day(series, **bat)
            rec[name] = settle(c, d, act, bat["deg"])
            if name == "model":
                rec["c"], rec["d"] = c, d
        rows.append(rec)
    out = pd.DataFrame(rows).dropna(subset=["perfect", "model", "naive"])

    # Gate: perfect foresight is the ceiling on EVERY day; violation is a bug.
    bad = out[out["model"] > out["perfect"] + 1e-4]
    if len(bad):
        raise AssertionError(f"perfect < model on {len(bad)} day(s), e.g. {bad['date'].iloc[0]} "
                             f"- optimizer bug, stopping")
    bad = out[out["naive"] > out["perfect"] + 1e-4]
    if len(bad):
        raise AssertionError(f"perfect < naive on {len(bad)} day(s) - optimizer bug, stopping")
    return out


def commit_integrity_check(replay: pd.DataFrame, sim: pd.DataFrame, bat: dict,
                           n_samples: int = 8, price_col: str = "p50") -> None:
    """Truncation-style proof that committed schedules never saw actuals:
    rebuild N sampled days' schedules from a forecast-only view (actuals and
    naives stripped) and require identical dispatch."""
    rng = np.random.default_rng(0)
    days = sim["date"].to_numpy()
    fc_only = replay.drop(columns=[c for c in ("actual", "naive", "naive_weekly")
                                   if c in replay.columns])
    for day in rng.choice(days, size=min(n_samples, len(days)), replace=False):
        g = fc_only[fc_only["date"] == day]
        c, d = optimize_day(g[price_col].to_numpy(dtype=float), **bat)
        row = sim[sim["date"] == day].iloc[0]
        if not (np.allclose(c, row["c"], atol=1e-6) and np.allclose(d, row["d"], atol=1e-6)):
            raise AssertionError(
                f"commit integrity violation on {day}: schedule from the forecast-only "
                f"view differs from the committed one"
            )
    print(f"[sim] commit-then-settle integrity: {min(n_samples, len(days))} sampled days "
          f"rebuilt from forecast-only views, schedules identical")


def summarize(sim: pd.DataFrame, power: float, label: str) -> dict:
    n = len(sim)
    out = {"label": label, "days": n}
    for name in ("perfect", "model", "naive"):
        total = sim[name].sum()
        per_mw_day = total / n / power
        out[name] = {"total": total, "mw_day": per_mw_day,
                     "kw_yr": per_mw_day * 365.0 / 1000.0}
    out["capture"] = out["model"]["total"] / out["perfect"]["total"]
    out["fcst_value_kw_yr"] = out["model"]["kw_yr"] - out["naive"]["kw_yr"]
    print(f"\n[sim] {label}: {n} days, {power:.0f} MW / battery")
    print(f"{'':>10}{'$/day total':>14}{'$/MW-day':>11}{'$/kW-yr':>9}")
    for name in ("perfect", "model", "naive"):
        r = out[name]
        print(f"{name:>10}{r['total'] / n:>14,.0f}{r['mw_day']:>11.0f}{r['kw_yr']:>9.1f}")
    print(f"[sim] capture rate (model/perfect): {out['capture']:.1%} | "
          f"forecast value (model - naive): {out['fcst_value_kw_yr']:+.1f} $/kW-yr")
    return out


# ---------------------------------------------------------------------------
# Exhibits
# ---------------------------------------------------------------------------

def plot_dispatch_day(replay: pd.DataFrame, sim: pd.DataFrame, day: str, bat: dict,
                      out_path: Path) -> None:
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    g = replay[replay["date"] == day]
    row = sim[sim["date"] == day].iloc[0]
    he = g["he_pt"].to_numpy()
    fig, ax = plt.subplots(figsize=(9, 4.5))
    ax2 = ax.twinx()
    ax.bar(he, row["d"], color="tab:green", alpha=0.6, label="discharge (MW)")
    ax.bar(he, -np.asarray(row["c"]), color="tab:red", alpha=0.6, label="charge (MW)")
    ax2.plot(he, g["actual"], color="black", lw=1.5, label="actual price")
    ax2.plot(he, g["p50"], color="tab:blue", lw=1.2, ls="--", label="committed P50")
    ax.set_xlabel("Hour ending (Pacific)")
    ax.set_ylabel("dispatch (MW)")
    ax2.set_ylabel("$/MWh")
    ax.axhline(0, color="gray", lw=0.5)
    ax.set_title(f"Committed dispatch vs price - {day} "
                 f"(model rev \\${row['model']:,.0f}, perfect \\${row['perfect']:,.0f})")
    h1, l1 = ax.get_legend_handles_labels()
    h2, l2 = ax2.get_legend_handles_labels()
    ax.legend(h1 + h2, l1 + l2, loc="upper left", fontsize=8)
    fig.tight_layout()
    fig.savefig(out_path, dpi=150)
    plt.close(fig)
    print(f"[sim] dispatch exhibit -> {out_path}")


def cmd_tb4(args) -> None:
    """Monthly TB4 spread (top-4 minus bottom-4 hourly DA prices per day)."""
    lmp = load_cache(Path(args.data_dir) / f"lmp_{args.node}.csv")
    if lmp is None:
        raise SystemExit("No LMP cache. Run the estimator's fetch first.")
    s = lmp["lmp"]
    day = pd.Index(s.index.tz_convert(LA_TZ).date)

    def tb4(v: pd.Series) -> float:
        v = np.sort(v.to_numpy())
        return float(v[-4:].mean() - v[:4].mean()) if len(v) >= 8 else np.nan

    daily = s.groupby(day).apply(tb4).dropna()
    month = pd.Series(daily.values,
                      index=pd.to_datetime([f"{d:%Y-%m}-01" for d in daily.index]))
    monthly = month.groupby(month.index).mean()

    x = np.arange(len(daily), dtype=float)
    slope_yr = float(np.polyfit(x, daily.to_numpy(), 1)[0] * 365.0)
    print(f"[tb4] {len(daily)} days {daily.index.min()} -> {daily.index.max()}")
    print(f"[tb4] mean TB4 spread {daily.mean():.2f} $/MWh | linear trend "
          f"{slope_yr:+.2f} $/MWh per year")

    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    fig, ax = plt.subplots(figsize=(9, 4))
    ax.plot(monthly.index, monthly.values, marker="o", lw=1.5)
    fit = np.polyfit(x, daily.to_numpy(), 1)
    ax.plot([monthly.index.min(), monthly.index.max()],
            [np.polyval(fit, 0), np.polyval(fit, x[-1])],
            ls="--", color="gray", label=f"trend {slope_yr:+.1f} $/MWh/yr")
    ax.set_ylabel("TB4 spread ($/MWh)")
    ax.set_title(f"CAISO DA {args.node} - monthly TB4 spread (top4 - bottom4 hours)")
    ax.grid(alpha=0.3)
    ax.legend()
    fig.tight_layout()
    out = Path(args.out_dir) / "tb4_trend.png"
    fig.savefig(out, dpi=150)
    plt.close(fig)
    print(f"[tb4] wrote {out}")


# ---------------------------------------------------------------------------
# Selftest and CLI
# ---------------------------------------------------------------------------

def selftest() -> None:
    bat = dict(power=100.0, energy=400.0, rte=0.86, cycles=1.0, deg=3.0, soc0=0.5)
    # Monotone-increasing prices: charge early, discharge late, positive revenue.
    p = np.linspace(10.0, 110.0, 24)
    c, d = optimize_day(p, **bat)
    com_c = float(np.sum(np.arange(24) * c) / max(c.sum(), 1e-9))
    com_d = float(np.sum(np.arange(24) * d) / max(d.sum(), 1e-9))
    assert c.sum() > 1.0 and d.sum() > 1.0, "monotone day should dispatch"
    assert com_c < com_d, f"charge (t~{com_c:.1f}) must precede discharge (t~{com_d:.1f})"
    rev = settle(c, d, p, bat["deg"])
    assert rev > 0, f"monotone day revenue {rev:.2f} should be positive"
    # Flat prices: losses + degradation make inactivity optimal -> ~zero revenue.
    pf = np.full(24, 40.0)
    cf, df_ = optimize_day(pf, **bat)
    rev_f = settle(cf, df_, pf, bat["deg"])
    assert abs(rev_f) < 1e-6 and df_.sum() < 1e-6, f"flat day should sit idle, rev={rev_f:.4f}"
    # DST-length days must solve too.
    for T in (23, 25):
        optimize_day(np.linspace(20, 80, T), **bat)
    print(f"[selftest] LP OK: monotone day charges t~{com_c:.1f} discharges t~{com_d:.1f} "
          f"(rev ${rev:,.0f}); flat day idle; 23/25h days solve")


def cmd_run(args) -> None:
    bat = dict(power=args.power, energy=args.energy, rte=args.rte,
               cycles=args.cycles, deg=args.deg, soc0=args.soc0)
    out_dir = Path(args.out_dir)

    k1 = pd.read_csv(args.replay_k1, dtype={"date": str})
    k3 = pd.read_csv(args.replay_k3, dtype={"date": str})
    _assert_recentered(k1, args.replay_k1)
    _assert_recentered(k3, args.replay_k3)

    # Headline: k=1, OOS only; in-sample summarized separately, never blended.
    sims = {}
    k1_oos = run_sim(k1[k1["in_sample"] == 0], bat)
    commit_integrity_check(k1[k1["in_sample"] == 0], k1_oos, bat)
    sims["k1_oos"] = summarize(k1_oos, bat["power"], "k=1 OOS holdout (headline)")
    if (k1["in_sample"] == 1).any():
        sims["k1_is"] = summarize(run_sim(k1[k1["in_sample"] == 1], bat), bat["power"],
                                  "k=1 in-sample (separate)")

    # Horizon cost: same battery, schedules committed on the D+3 forecast.
    k3_oos = run_sim(k3[k3["in_sample"] == 0], bat)
    sims["k3_oos"] = summarize(k3_oos, bat["power"], "k=3 OOS (horizon cost)")

    # Bias experiment: identical days, P50 before vs after recentering (k=3).
    k3b = run_sim(k3[k3["in_sample"] == 0], bat, price_col="p50_before")
    sub = k3[k3["in_sample"] == 0]
    mae_after = float((sub["actual"] - sub["p50"]).abs().mean())
    mae_before = float((sub["actual"] - sub["p50_before"]).abs().mean())
    n3 = len(k3_oos)
    print(f"\n[sim] bias experiment (k=3 OOS, same days, same battery):")
    print(f"{'':>22}{'MAE':>8}{'bias':>8}{'model $/kW-yr':>15}")
    for lab, mae, b, frame in (
        ("before recentering", mae_before,
         float((sub["p50_before"] - sub["actual"]).mean()), k3b),
        ("after recentering", mae_after,
         float((sub["p50"] - sub["actual"]).mean()), k3_oos),
    ):
        kwyr = frame["model"].sum() / len(frame) / bat["power"] * 365.0 / 1000.0
        print(f"{lab:>22}{mae:>8.2f}{b:>+8.2f}{kwyr:>15.1f}")

    # Gate: model must beat naive on OOS total revenue (stop, don't tune).
    if sims["k1_oos"]["model"]["total"] <= sims["k1_oos"]["naive"]["total"]:
        raise SystemExit("[gates] FAIL: model <= naive on k=1 OOS total revenue - stopping")
    print("\n[gates] PASS: perfect >= model on every day (both windows)")
    print(f"[gates] PASS: model > naive on k=1 OOS total revenue "
          f"({sims['k1_oos']['model']['total']:,.0f} vs {sims['k1_oos']['naive']['total']:,.0f})")

    # Representative dispatch exhibit: the median-model-revenue OOS day.
    med_day = k1_oos.sort_values("model").iloc[len(k1_oos) // 2]["date"]
    plot_dispatch_day(k1[k1["in_sample"] == 0], k1_oos, med_day, bat,
                      out_dir / "dispatch_day.png")


def main() -> None:
    p = argparse.ArgumentParser(description="DA battery arbitrage sim on estimator forecasts")
    p.add_argument("--node", default="TH_SP15_GEN-APND")
    p.add_argument("--data-dir", default="data")
    p.add_argument("--out-dir", default="forecasts")
    p.add_argument("--power", type=float, default=100.0, help="MW")
    p.add_argument("--energy", type=float, default=400.0, help="MWh")
    p.add_argument("--rte", type=float, default=0.86)
    p.add_argument("--cycles", type=float, default=1.0)
    p.add_argument("--deg", type=float, default=3.0, help="$/MWh discharged")
    p.add_argument("--soc0", type=float, default=0.5)
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("selftest")
    r = sub.add_parser("run")
    r.add_argument("--replay-k1", required=True)
    r.add_argument("--replay-k3", required=True)
    sub.add_parser("tb4")
    args = p.parse_args()
    if args.cmd == "selftest":
        selftest()
    elif args.cmd == "run":
        cmd_run(args)
    elif args.cmd == "tb4":
        cmd_tb4(args)


if __name__ == "__main__":
    sys.exit(main())
