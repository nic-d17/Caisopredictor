#!/usr/bin/env python3
"""Regenerate the README figures and the numbers quoted beside them.

Inputs (all committed to the repo):
  forecasts/scorecard.csv           live forecasts, issued before the 10:00 PT bid deadline
  docs/eval/replay_k1_*.csv         `caiso_dam_estimator.py replay --k 1` output
  docs/eval/replay_k3_*.csv         `caiso_dam_estimator.py replay --k 3` output
  docs/eval/backtest_*.log          `caiso_dam_estimator.py backtest` output
  data/lmp_<node>.csv               day-ahead price history

Outputs:
  docs/img/<figure>-light.png and -dark.png   (GitHub picks one by theme)
  docs/eval/metrics.json                      every number the README quotes

Usage:  python scripts/make_readme_figures.py
"""
from __future__ import annotations

import glob
import json
import re
import sys
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.dates
import matplotlib.pyplot as plt
import matplotlib.ticker
import numpy as np
import pandas as pd
from matplotlib.patches import Polygon

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from battery_sim import optimize_day, settle  # noqa: E402

NODE = "TH_SP15_GEN-APND"
LA = "America/Los_Angeles"
FREEZE = "2026-07-13"       # first delivery day after models + routing were frozen (2026-07-12)
PREFECT = "2026-10-04"      # first delivery day issued by the Prefect deployment
IMG = ROOT / "docs" / "img"
EVAL = ROOT / "docs" / "eval"
BAT = dict(power=100.0, energy=400.0, rte=0.86, cycles=1.0, deg=3.0, soc0=0.5)

# Chart tokens: a validated categorical palette (blue, orange, aqua) stepped for
# each surface, text in text colours only, hairline solid grid.
THEMES = {
    "light": dict(surface="#fcfcfb", text="#0b0b0b", text2="#52514e", grid="#e7e6e2",
                  s1="#2a78d6", s2="#eb6834", s3="#1baf7a", mute="#9c9b95", mute2="#cbcac5"),
    "dark": dict(surface="#1a1a19", text="#f0efec", text2="#c3c2b7", grid="#30302e",
                 s1="#3987e5", s2="#d95926", s3="#199e70", mute="#85847e", mute2="#4f4f4c"),
}
DPI = 200
FONT = ["Helvetica Neue", "Helvetica", "Arial", "DejaVu Sans"]


# ---------------------------------------------------------------------------
# Data
# ---------------------------------------------------------------------------

def load() -> dict:
    live = pd.read_csv(ROOT / "forecasts" / "scorecard.csv", dtype={"date": str})
    k1 = pd.read_csv(sorted(glob.glob(str(EVAL / "replay_k1_*.csv")))[-1], dtype={"date": str})
    k3 = pd.read_csv(sorted(glob.glob(str(EVAL / "replay_k3_*.csv")))[-1], dtype={"date": str})
    lmp = pd.read_csv(ROOT / "data" / f"lmp_{NODE}.csv", index_col=0, parse_dates=True)["lmp"]
    pt = lmp.index.tz_convert(LA)
    hourly = pd.DataFrame({"date": pt.strftime("%Y-%m-%d"), "he_pt": pt.hour + 1,
                           "lmp": lmp.to_numpy()}).drop_duplicates(["date", "he_pt"], keep="last")
    # yesterday's price at the same hour, as a baseline for the live days
    prev = hourly.copy()
    prev["date"] = (pd.to_datetime(prev["date"]) + pd.Timedelta(days=1)).dt.strftime("%Y-%m-%d")
    live = live.merge(prev.rename(columns={"lmp": "naive"}), on=["date", "he_pt"], how="left")
    bt = parse_backtest(sorted(glob.glob(str(EVAL / "backtest_*.log")))[-1])
    return dict(live=live, k1=k1, k3=k3, hourly=hourly, bt=bt)


def parse_backtest(path: str) -> pd.DataFrame:
    rows = []
    pat = re.compile(r"^\s*(\d)\s+(near|far)\s+(\d+)\s+([\d.]+)\s+([+-][\d.]+)\s+(\d+)%\s+\|\s+"
                     r"([\d.]+)\s+([+-][\d.]+)\s+(\d+)%\s+\|\s+([\d.]+)\s+([\d.]+)\s+([+-][\d.]+)")
    for line in Path(path).read_text().splitlines():
        m = pat.match(line)
        if m:
            g = m.groups()
            rows.append(dict(k=int(g[0]), bundle=g[1], rows=int(g[2]), mae_before=float(g[3]),
                             bias_before=float(g[4]), cover_before=int(g[5]) / 100,
                             mae=float(g[6]), bias=float(g[7]), cover=int(g[8]) / 100,
                             naive_recent=float(g[9]), naive_weekly=float(g[10])))
    out = pd.DataFrame(rows)
    out["best_naive"] = out[["naive_recent", "naive_weekly"]].min(axis=1)
    return out


def score(d: pd.DataFrame, col: str = "p50") -> dict:
    e = d[col] - d["actual"]
    out = dict(days=int(d["date"].nunique()), hours=len(d), mae=float(e.abs().mean()),
               rmse=float(np.sqrt((e ** 2).mean())), bias=float(e.mean()))
    if {"p10", "p90"} <= set(d.columns) and col == "p50":
        out["coverage"] = float(((d["actual"] >= d["p10"]) & (d["actual"] <= d["p90"])).mean())
        out["below_p10"] = float((d["actual"] < d["p10"]).mean())
        out["above_p90"] = float((d["actual"] > d["p90"]).mean())
    return out


def paired(d: pd.DataFrame, a: str = "p50", b: str = "naive") -> dict:
    """Daily paired comparison of two forecasts: win rate and t-statistic."""
    g = d.assign(ea=(d[a] - d["actual"]).abs(), eb=(d[b] - d["actual"]).abs()) \
         .groupby("date").agg(ea=("ea", "mean"), eb=("eb", "mean"))
    diff = g["eb"] - g["ea"]
    return dict(win_rate=float((diff > 0).mean()), mean_gain=float(diff.mean()),
                t_stat=float(diff.mean() / (diff.std(ddof=1) / np.sqrt(len(diff)))))


def battery(d: pd.DataFrame) -> dict:
    """Commit-then-settle revenue for four schedules on the same days ($/kW-yr)."""
    tot = dict(perfect=0.0, model=0.0, naive_recent=0.0, naive_weekly=0.0)
    days = 0
    for _, g in d.groupby("date", sort=True):
        act = g["actual"].to_numpy(float)
        srcs = dict(perfect=act, model=g["p50"].to_numpy(float),
                    naive_recent=g["naive"].to_numpy(float),
                    naive_weekly=g["naive_weekly"].to_numpy(float))
        if any(np.isnan(v).any() for v in srcs.values()):
            continue
        days += 1
        for name, prices in srcs.items():
            c, dis = optimize_day(prices, **BAT)
            tot[name] += settle(c, dis, act, BAT["deg"])
    out = {k: v / days / BAT["power"] * 365.0 / 1000.0 for k, v in tot.items()}
    out["days"] = days
    out["capture_model"] = tot["model"] / tot["perfect"]
    out["capture_naive_recent"] = tot["naive_recent"] / tot["perfect"]
    out["capture_naive_weekly"] = tot["naive_weekly"] / tot["perfect"]
    return out


def metrics(D: dict) -> dict:
    live, k1, k3 = D["live"], D["k1"], D["k3"]
    pristine = k1[k1["date"] >= FREEZE]
    since = live[live["date"] >= PREFECT]
    span = pd.date_range(PREFECT, since["date"].max())
    both = live.merge(k1, on=["date", "he_pt"], suffixes=("_live", "_rep"))

    def mae(d: pd.DataFrame, a: str, b: str = "actual") -> float:
        return float((d[a] - d[b]).abs().mean())

    frozen = score(pristine, "p50_before")
    M = dict(
        generated_from=dict(scorecard_through=live["date"].max(), replay_through=k1["date"].max(),
                            freeze=FREEZE, prefect_since=PREFECT),
        live_all={**score(live), "naive_recent_mae": mae(live, "naive"), **paired(live),
                  "first": live["date"].min(), "last": live["date"].max()},
        live_since_prefect={**score(since), "naive_recent_mae": mae(since, "naive"),
                            **paired(since), "scheduled_days": len(span),
                            "missed_days": int(len(span) - since["date"].nunique())},
        replay_pristine={**score(pristine), "frozen_model_mae": frozen["mae"],
                         "frozen_model_bias": frozen["bias"],
                         "naive_recent_mae": mae(pristine, "naive"),
                         "naive_weekly_mae": mae(pristine, "naive_weekly"),
                         "mean_price": float(pristine["actual"].mean()), **paired(pristine),
                         "first": pristine["date"].min(), "last": pristine["date"].max()},
        live_vs_replay=dict(days=int(both["date"].nunique()),
                            mean_abs_p50_diff=mae(both, "p50_live", "p50_rep"),
                            corr=float(np.corrcoef(both["p50_live"], both["p50_rep"])[0, 1]),
                            live_mae=mae(both, "p50_live", "actual_live"),
                            replay_mae=mae(both, "p50_rep", "actual_rep")),
        battery_k1=battery(pristine),
        battery_k3=battery(k3[k3["date"] >= FREEZE]),
        horizon=D["bt"].to_dict(orient="records"),
    )
    for key in ("replay_pristine", "live_since_prefect"):
        M[key]["skill_vs_naive_recent"] = 1 - M[key]["mae"] / M[key]["naive_recent_mae"]
    M["monthly"] = monthly(pristine).reset_index().to_dict(orient="records")
    M["monthly_live"] = monthly_live(live).reset_index().to_dict(orient="records")
    return M


def monthly(p: pd.DataFrame) -> pd.DataFrame:
    p = p.assign(month=p["date"].str[:7], am=(p["p50"] - p["actual"]).abs(),
                 ab=(p["p50_before"] - p["actual"]).abs(), an=(p["naive"] - p["actual"]).abs(),
                 aw=(p["naive_weekly"] - p["actual"]).abs(), b=p["p50"] - p["actual"],
                 bb=p["p50_before"] - p["actual"],
                 hit=(p["actual"] >= p["p10"]) & (p["actual"] <= p["p90"]))
    return p.groupby("month").agg(days=("date", "nunique"), mean_price=("actual", "mean"),
                                  model=("am", "mean"), frozen_model=("ab", "mean"),
                                  naive_recent=("an", "mean"), naive_weekly=("aw", "mean"),
                                  bias=("b", "mean"), bias_frozen=("bb", "mean"),
                                  coverage=("hit", "mean"))


def monthly_live(live: pd.DataFrame) -> pd.DataFrame:
    p = live.assign(month=live["date"].str[:7], am=(live["p50"] - live["actual"]).abs(),
                    an=(live["naive"] - live["actual"]).abs(), b=live["p50"] - live["actual"],
                    hit=(live["actual"] >= live["p10"]) & (live["actual"] <= live["p90"]))
    return p.groupby("month").agg(days=("date", "nunique"), model=("am", "mean"),
                                  naive_recent=("an", "mean"), bias=("b", "mean"),
                                  coverage=("hit", "mean"))


# ---------------------------------------------------------------------------
# Chart scaffolding
# ---------------------------------------------------------------------------

def esc(s: str) -> str:
    """A literal dollar sign, not the start of matplotlib mathtext."""
    return s.replace("$", r"\$")


def new_fig(t: dict, title: str, subtitle: str, h: float = 4.3, w: float = 8.4,
            top: float = 0.745, bottom: float = 0.12, left: float = 0.075, right: float = 0.965,
            head_left: float | None = None):
    fig = plt.figure(figsize=(w, h), dpi=DPI, facecolor=t["surface"])
    ax = fig.add_axes([left, bottom, right - left, top - bottom])
    style(ax, t)
    headline(fig, t, title, subtitle, left if head_left is None else head_left, h)
    return fig, ax


def signed(v: float) -> str:
    return f"{v:+.1f}".replace("-", "\u2212")


def headline(fig, t: dict, title: str, subtitle: str, left: float, h: float) -> None:
    fig.text(left, 0.955, esc(title), color=t["text"], fontsize=12.5, fontweight="bold",
             ha="left", va="top", fontfamily=FONT)
    fig.text(left, 0.955 - 0.30 / h, esc(subtitle), color=t["text2"], fontsize=9.2, ha="left",
             va="top", fontfamily=FONT)


def style(ax, t: dict, grid_axis: str = "y") -> None:
    ax.set_facecolor(t["surface"])
    for s in ("top", "right", "left"):
        ax.spines[s].set_visible(False)
    ax.spines["bottom"].set_color(t["grid"])
    ax.spines["bottom"].set_linewidth(0.8)
    ax.tick_params(colors=t["text2"], length=0, labelsize=8.6, pad=5)
    for lab in ax.get_xticklabels() + ax.get_yticklabels():
        lab.set_fontfamily(FONT)
    ax.grid(axis=grid_axis, color=t["grid"], linewidth=0.8, linestyle="-")
    ax.set_axisbelow(True)


def legend(ax, t: dict, handles, labels, y: float = 1.10, ncol: int = 4) -> None:
    lg = ax.legend(handles, labels, loc="upper left", bbox_to_anchor=(-0.008, y), ncol=ncol,
                   frameon=False, fontsize=8.8, handlelength=1.6, columnspacing=1.6,
                   handletextpad=0.6, borderaxespad=0.0, prop={"family": FONT, "size": 8.8})
    for txt in lg.get_texts():
        txt.set_color(t["text2"])


def px(ax, n: float) -> tuple[float, float]:
    """n screen pixels expressed in data units (x, y) for this axes."""
    inv = ax.transData.inverted()
    a, b = inv.transform((0, 0)), inv.transform((n, n))
    return abs(b[0] - a[0]), abs(b[1] - a[1])


def rbar_v(ax, x: float, h: float, width: float, color: str, r_px: float = 8) -> None:
    """Column from the baseline with a rounded data-end and a square base."""
    rx, ry = px(ax, r_px)
    rx, ry = min(rx, width / 2), min(ry, h)
    x0, x1 = x - width / 2, x + width / 2
    a = np.linspace(0, np.pi / 2, 12)
    right = np.c_[x1 - rx + rx * np.cos(a), h - ry + ry * np.sin(a)]
    left = np.c_[x0 + rx + rx * np.cos(a + np.pi / 2), h - ry + ry * np.sin(a + np.pi / 2)]
    ax.add_patch(Polygon(np.vstack([[x0, 0], [x1, 0], right, left]), closed=True,
                         facecolor=color, edgecolor="none", zorder=3))


def rbar_h(ax, y: float, w: float, height: float, color: str, r_px: float = 8) -> None:
    """Horizontal bar from the baseline with a rounded data-end."""
    rx, ry = px(ax, r_px)
    rx, ry = min(rx, w), min(ry, height / 2)
    y0, y1 = y - height / 2, y + height / 2
    a = np.linspace(-np.pi / 2, 0, 12)
    low = np.c_[w - rx + rx * np.cos(a), y0 + ry + ry * np.sin(a)]
    high = np.c_[w - rx + rx * np.cos(a + np.pi / 2), y1 - ry + ry * np.sin(a + np.pi / 2)]
    ax.add_patch(Polygon(np.vstack([[0, y0], low, high, [0, y1]]), closed=True,
                         facecolor=color, edgecolor="none", zorder=3))


def save(fig, name: str, mode: str) -> None:
    IMG.mkdir(parents=True, exist_ok=True)
    fig.savefig(IMG / f"{name}-{mode}.png", dpi=DPI, facecolor=fig.get_facecolor())
    plt.close(fig)


def line_key(color: str, lw: float = 2.0):
    return plt.Line2D([], [], color=color, lw=lw, solid_capstyle="round")


MONTHS = {"01": "Jan", "02": "Feb", "03": "Mar", "04": "Apr", "05": "May", "06": "Jun",
          "07": "Jul", "08": "Aug", "09": "Sep", "10": "Oct", "11": "Nov", "12": "Dec"}


def month_label(m: str) -> str:
    return MONTHS[m[5:7]]


# ---------------------------------------------------------------------------
# Figures
# ---------------------------------------------------------------------------

def fig_hero(D, M, t, mode, n_days: int = 10) -> None:
    live = D["live"]
    days = sorted(live["date"].unique())[-n_days:]
    d = live[live["date"].isin(days)].sort_values(["date", "he_pt"]).reset_index(drop=True)
    x = np.arange(len(d))
    mae = float((d["p50"] - d["actual"]).abs().mean())
    fig, ax = new_fig(
        t, f"Live forecasts against cleared prices, the last {n_days} delivery days",
        f"SP15 day-ahead price, $/MWh, hourly. Each forecast was committed before the 10:00 PT "
        f"bid deadline. MAE here: ${mae:.2f}.")
    ax.fill_between(x, d["p10"], d["p90"], color=t["s1"], alpha=0.16, linewidth=0, zorder=2)
    ax.plot(x, d["actual"], color=t["text"], lw=1.5, solid_capstyle="round", zorder=4)
    ax.plot(x, d["p50"], color=t["s1"], lw=2.0, solid_capstyle="round", zorder=5)
    starts = d.index[d["date"] != d["date"].shift()].to_numpy()
    ax.set_xticks(starts + 11.5)
    ax.set_xticklabels([pd.Timestamp(v).strftime("%b %-d") for v in days])
    for s in starts[1:]:
        ax.axvline(s - 0.5, color=t["grid"], lw=0.8, zorder=1)
    ax.set_xlim(-1, len(d))
    ax.grid(axis="x", visible=False)
    legend(ax, t, [line_key(t["s1"]), line_key(t["text"], 1.5),
                   plt.Rectangle((0, 0), 1, 1, fc=t["s1"], alpha=0.16, ec="none")],
           ["P50 forecast", "Cleared price", "P10 to P90 band"])
    save(fig, "live_recent", mode)


def fig_rolling(D, M, t, mode) -> None:
    k1 = D["k1"]
    p = k1[k1["date"] >= "2026-07-06"]
    g = p.assign(am=(p["p50"] - p["actual"]).abs(), an=(p["naive"] - p["actual"]).abs()) \
         .groupby("date").agg(am=("am", "mean"), an=("an", "mean"))
    g.index = pd.to_datetime(g.index)
    roll = g.rolling(7, min_periods=7).mean().loc[FREEZE:]
    live_days = pd.to_datetime(sorted(D["live"]["date"].unique()))
    live_days = live_days[(live_days >= roll.index.min()) & (live_days <= roll.index.max())]

    fig = plt.figure(figsize=(8.4, 4.5), dpi=DPI, facecolor=t["surface"])
    ax = fig.add_axes([0.075, 0.215, 0.80, 0.535])
    strip = fig.add_axes([0.075, 0.105, 0.80, 0.035], sharex=ax)
    style(ax, t)
    headline(fig, t, "Forecast error since the model was frozen, against yesterday's prices",
             "Mean absolute error, $/MWh, 7-day rolling mean. Every day replayed out of sample "
             "with the model and settings as frozen on July 12.", 0.075, 4.5)
    ax.plot(roll.index, roll["an"], color=t["mute"], lw=2.0, solid_capstyle="round", zorder=3)
    ax.plot(roll.index, roll["am"], color=t["s1"], lw=2.0, solid_capstyle="round", zorder=4)
    ax.set_ylim(0, max(roll["an"].max(), roll["am"].max()) * 1.12)
    end = roll.index.max()
    ax.yaxis.set_major_locator(matplotlib.ticker.MultipleLocator(5))
    ax.tick_params(labelbottom=False)
    legend(ax, t, [line_key(t["s1"]), line_key(t["mute"])], ["Model", "Yesterday's prices (naive)"],
           y=1.115)

    strip.set_facecolor(t["surface"])
    for s in strip.spines.values():
        s.set_visible(False)
    strip.vlines(live_days, 0, 1, color=t["s1"], lw=1.6)
    strip.set_ylim(0, 1)
    strip.set_yticks([])
    strip.tick_params(colors=t["text2"], length=0, labelsize=8.6, pad=5)
    strip.xaxis.set_major_locator(matplotlib.dates.MonthLocator())
    strip.xaxis.set_major_formatter(matplotlib.dates.DateFormatter("%b"))
    for lab in strip.get_xticklabels():
        lab.set_fontfamily(FONT)
    strip.set_xlim(roll.index.min() - pd.Timedelta(days=2), end + pd.Timedelta(days=2))
    fig.text(0.885, 0.122, f"live forecast\nissued ({len(live_days)} days)", color=t["text2"],
             fontsize=8.0, ha="left", va="center", fontfamily=FONT, linespacing=1.25)
    save(fig, "rolling_mae", mode)


def fig_monthly(D, M, t, mode) -> None:
    m = monthly(D["k1"][D["k1"]["date"] >= FREEZE])
    fig, ax = new_fig(t, "Monthly error, model against two naive baselines",
                      "Mean absolute error, $/MWh, out-of-sample replay. July covers Jul 13 to 31. "
                      "Lower is better.")
    xs = np.arange(len(m))
    ax.set_xlim(-0.6, len(m) - 0.4)
    ax.set_ylim(0, m["naive_weekly"].max() * 1.10)
    fig.canvas.draw()
    bw = px(ax, 44)[0]          # 22 px at 100 dpi: under the 24 px cap
    gap = px(ax, 4)[0]
    series = [("model", t["s1"]), ("naive_recent", t["mute"]), ("naive_weekly", t["mute2"])]
    for j, (col, color) in enumerate(series):
        for i, v in enumerate(m[col]):
            rbar_v(ax, xs[i] + (j - 1) * (bw + gap), v, bw, color)
    for i, v in enumerate(m["model"]):
        ax.text(xs[i] - (bw + gap), v + m["naive_weekly"].max() * 0.018, f"{v:.1f}",
                color=t["text"], fontsize=8.6, ha="center", va="bottom", fontfamily=FONT)
    ax.set_xticks(xs)
    ax.set_xticklabels([month_label(v) for v in m.index])
    ax.yaxis.set_major_locator(matplotlib.ticker.MultipleLocator(5))
    ax.grid(axis="x", visible=False)
    legend(ax, t, [plt.Rectangle((0, 0), 1, 1, fc=c, ec="none") for _, c in series],
           ["Model", "Yesterday's prices", "Last week's prices"])
    save(fig, "monthly_mae", mode)


def fig_hourly(D, M, t, mode) -> None:
    p = D["k1"][D["k1"]["date"] >= FREEZE]
    g = p.assign(am=(p["p50"] - p["actual"]).abs(), an=(p["naive"] - p["actual"]).abs()) \
         .groupby("he_pt").agg(am=("am", "mean"), an=("an", "mean")).loc[1:24]
    fig, ax = new_fig(t, "Where in the day the error sits",
                      "Mean absolute error by hour ending (Pacific), $/MWh, out-of-sample replay "
                      f"{pd.Timestamp(FREEZE):%b %-d} to {pd.Timestamp(p['date'].max()):%b %-d}.")
    ax.plot(g.index, g["an"], color=t["mute"], lw=2.0, solid_capstyle="round", zorder=3)
    ax.plot(g.index, g["am"], color=t["s1"], lw=2.0, solid_capstyle="round", zorder=4)
    ax.set_ylim(0, max(g["an"].max(), g["am"].max()) * 1.12)
    ax.set_xlim(0.5, 24.5)
    ax.set_xticks([1, 4, 8, 12, 16, 20, 24])
    peak = int(g["am"].idxmax())
    ax.annotate(f"hour {peak}: {g['am'].max():.1f}", (peak, g["am"].max()), xytext=(9, 0),
                textcoords="offset points", color=t["text"], fontsize=8.6, va="center",
                fontfamily=FONT)
    M["hourly"] = [dict(he_pt=int(h), model=float(r.am), naive_recent=float(r.an))
                   for h, r in g.iterrows()]
    ax.grid(axis="x", visible=False)
    legend(ax, t, [line_key(t["s1"]), line_key(t["mute"])], ["Model", "Yesterday's prices (naive)"])
    save(fig, "hourly_mae", mode)


def fig_coverage(D, M, t, mode) -> None:
    m = monthly(D["k1"][D["k1"]["date"] >= FREEZE])
    fig, ax = new_fig(t, "How often the cleared price landed inside the P10 to P90 band",
                      "Share of hours, by month, out-of-sample replay. A calibrated band covers "
                      "80% of hours.")
    xs = np.arange(len(m))
    ax.axhline(0.80, color=t["text2"], lw=0.9, zorder=2)
    ax.text(len(m) - 0.55, 0.806, "nominal 80%", color=t["text2"], fontsize=8.6, ha="right",
            va="bottom", fontfamily=FONT)
    ax.plot(xs, m["coverage"], color=t["s1"], lw=2.0, solid_capstyle="round", zorder=4)
    ax.plot(xs, m["coverage"], "o", color=t["s1"], ms=8.5, mec=t["surface"], mew=2, zorder=5)
    for i, v in enumerate(m["coverage"]):
        ax.text(xs[i], v - 0.022, f"{v:.0%}", color=t["text"], fontsize=8.6, ha="center",
                va="top", fontfamily=FONT)
    ax.set_ylim(0.5, 1.0)
    ax.set_yticks([0.5, 0.6, 0.7, 0.8, 0.9, 1.0])
    ax.set_yticklabels(["50%", "60%", "70%", "80%", "90%", "100%"])
    ax.set_xlim(-0.5, len(m) - 0.5)
    ax.set_xticks(xs)
    ax.set_xticklabels([month_label(v) for v in m.index])
    ax.grid(axis="x", visible=False)
    save(fig, "coverage", mode)


def fig_recenter(D, M, t, mode) -> None:
    m = monthly(D["k1"][D["k1"]["date"] >= FREEZE])
    fig, ax = new_fig(t, "The frozen model drifted low; the walk-forward layer pulled it back",
                      "Mean forecast bias by month, $/MWh (forecast minus cleared price), "
                      "out-of-sample replay.", left=0.085)
    ys = np.arange(len(m))[::-1]
    ax.axvline(0, color=t["text2"], lw=0.9, zorder=2)
    for y, a, b in zip(ys, m["bias_frozen"], m["bias"], strict=True):
        ax.plot([a, b], [y, y], color=t["mute2"], lw=2.0, solid_capstyle="round", zorder=3)
    ax.plot(m["bias_frozen"], ys, "o", color=t["mute"], ms=9, mec=t["surface"], mew=2, zorder=4)
    ax.plot(m["bias"], ys, "o", color=t["s1"], ms=9, mec=t["surface"], mew=2, zorder=5)
    for y, a, b in zip(ys, m["bias_frozen"], m["bias"], strict=True):
        ax.text(a - 0.28, y, signed(a), color=t["text2"], fontsize=8.6, ha="right", va="center",
                fontfamily=FONT)
        ax.text(b + 0.28, y, signed(b), color=t["text"], fontsize=8.6, ha="left", va="center",
                fontfamily=FONT)
    ax.set_yticks(ys)
    ax.set_yticklabels([month_label(v) for v in m.index])
    ax.set_ylim(-0.6, len(m) - 0.4)
    lo = min(m["bias_frozen"].min(), m["bias"].min())
    ax.set_xlim(lo - 1.6, max(m["bias"].max(), 0) + 1.6)
    ax.grid(axis="y", visible=False)
    ax.grid(axis="x", color=t["grid"], linewidth=0.8)
    dot = lambda c: plt.Line2D([], [], marker="o", ls="", color=c, ms=8, mec=t["surface"], mew=1.5)  # noqa: E731
    legend(ax, t, [dot(t["mute"]), dot(t["s1"])],
           ["Frozen model alone", "With walk-forward recentering (what ships)"])
    save(fig, "recentering", mode)


def fig_battery(D, M, t, mode) -> None:
    b = M["battery_k1"]
    rows = [("Perfect foresight (ceiling)", b["perfect"], t["mute2"]),
            ("Model forecast", b["model"], t["s1"]),
            ("Yesterday's prices", b["naive_recent"], t["mute"]),
            ("Last week's prices", b["naive_weekly"], t["mute"])]
    fig, ax = new_fig(t, "For a battery, the forecast earns about what yesterday's prices do",
                      f"Day-ahead arbitrage revenue, $/kW-year. 100 MW / 400 MWh battery, "
                      f"{b['days']} out-of-sample days, schedule committed on each price view.",
                      h=3.5, left=0.245, top=0.74, bottom=0.14, head_left=0.03)
    ax.set_xlim(0, b["perfect"] * 1.24)
    ax.set_ylim(-0.6, len(rows) - 0.4)
    fig.canvas.draw()
    bh = px(ax, 44)[1]
    for i, (_, v, color) in enumerate(rows):
        y = len(rows) - 1 - i
        rbar_h(ax, y, v, bh, color)
        note = "" if i == 0 else f"   {v / b['perfect']:.1%} of ceiling"
        ax.text(v + b["perfect"] * 0.012, y, f"{v:.1f}{note}",
                color=t["text"], fontsize=8.8, ha="left", va="center", fontfamily=FONT)
    ax.set_yticks(range(len(rows)))
    ax.set_yticklabels([r[0] for r in rows][::-1])
    ax.tick_params(axis="y", labelsize=9.0)
    ax.grid(axis="y", visible=False)
    ax.grid(axis="x", color=t["grid"], linewidth=0.8)
    ax.spines["bottom"].set_visible(False)
    ax.spines["left"].set_visible(True)
    ax.spines["left"].set_color(t["grid"])
    save(fig, "battery_value", mode)


def fig_horizon(D, M, t, mode) -> None:
    bt = D["bt"]
    fig, ax = new_fig(t, "Error grows with horizon, and the model stays ahead of naive",
                      "Mean absolute error, $/MWh, by days ahead, with issue-time data only. "
                      f"Backtest on {int(bt['rows'].iloc[0] / 24)} out-of-sample days.", right=0.86)
    ax.plot(bt["k"], bt["best_naive"], color=t["mute"], lw=2.0, solid_capstyle="round", zorder=3)
    ax.plot(bt["k"], bt["best_naive"], "o", color=t["mute"], ms=8.5, mec=t["surface"], mew=2,
            zorder=4)
    ax.plot(bt["k"], bt["mae"], color=t["s1"], lw=2.0, solid_capstyle="round", zorder=5)
    ax.plot(bt["k"], bt["mae"], "o", color=t["s1"], ms=8.5, mec=t["surface"], mew=2, zorder=6)
    for col, name in (("mae", "Model"), ("best_naive", "Best naive")):
        ax.annotate(f"{name}  {bt[col].iloc[-1]:.1f}", (7, bt[col].iloc[-1]), xytext=(10, 0),
                    textcoords="offset points", color=t["text2"], fontsize=8.6, va="center",
                    fontfamily=FONT, annotation_clip=False)
    ax.annotate(f"{bt['mae'].iloc[0]:.1f}", (1, bt["mae"].iloc[0]), xytext=(0, -13),
                textcoords="offset points", color=t["text"], fontsize=8.6, ha="center",
                fontfamily=FONT)
    ax.set_ylim(0, bt["best_naive"].max() * 1.12)
    ax.set_xlim(0.6, 7.4)
    ax.set_xticks(range(1, 8))
    ax.set_xticklabels([f"D+{k}" for k in range(1, 8)])
    ax.grid(axis="x", visible=False)
    legend(ax, t, [line_key(t["s1"]), line_key(t["mute"])],
           ["Model (near bundle at D+1, far bundle beyond)",
            "Best naive (yesterday's or last week's prices)"])
    save(fig, "horizon", mode)


def fig_tb4(D, M, t, mode) -> None:
    h = D["hourly"]

    def tb4(v: pd.Series) -> float:
        s = np.sort(v.to_numpy())
        return float(s[-4:].mean() - s[:4].mean()) if len(s) >= 23 else np.nan

    daily = h.groupby("date")["lmp"].apply(tb4).dropna()
    mon = daily.groupby(daily.index.str[:7]).mean()
    mon = mon[mon.index <= D["live"]["date"].max()[:7]]
    idx = pd.to_datetime(mon.index + "-15")
    yr = mon.groupby(mon.index.str[:4]).mean()
    fig, ax = new_fig(t, "Market context: the daily spread a 4-hour battery can capture",
                      "Mean of the four highest minus the four lowest hourly day-ahead prices "
                      "each day, $/MWh, monthly average (TB4).", right=0.945)
    ax.fill_between(idx, 0, mon.to_numpy(), color=t["s1"], alpha=0.10, linewidth=0, zorder=2)
    ax.plot(idx, mon.to_numpy(), color=t["s1"], lw=2.0, solid_capstyle="round", zorder=4)
    ax.set_ylim(0, mon.max() * 1.15)
    ax.xaxis.set_major_locator(matplotlib.dates.YearLocator())
    ax.xaxis.set_major_formatter(matplotlib.dates.DateFormatter("%Y"))
    ax.set_xlim(idx.min() - pd.Timedelta(days=20), idx.max() + pd.Timedelta(days=20))
    ax.grid(axis="x", visible=False)
    peak = mon.idxmax()
    ax.annotate(f"{MONTHS[peak[5:7]]} {peak[:4]}  {mon.max():.0f}",
                (pd.Timestamp(peak + "-15"), mon.max()),
                xytext=(8, 2), textcoords="offset points", color=t["text2"], fontsize=8.6,
                fontfamily=FONT)
    ax.annotate(f"{mon.iloc[-1]:.0f}", (idx[-1], mon.iloc[-1]), xytext=(7, 0),
                textcoords="offset points", color=t["text2"], fontsize=8.6, ha="left",
                va="center", fontfamily=FONT, annotation_clip=False)
    M["tb4"] = dict(yearly_mean={k: float(v) for k, v in yr.items()},
                    latest_month=mon.index[-1], latest=float(mon.iloc[-1]),
                    peak_month=peak, peak=float(mon.max()))
    save(fig, "tb4_spread", mode)


FIGS = [fig_hero, fig_rolling, fig_monthly, fig_hourly, fig_coverage, fig_recenter,
        fig_battery, fig_horizon, fig_tb4]


def main() -> None:
    D = load()
    M = metrics(D)
    for mode, t in THEMES.items():
        for f in FIGS:
            f(D, M, t, mode)
    (EVAL / "metrics.json").write_text(json.dumps(M, indent=2, default=float) + "\n")
    lp, rp, b = M["live_since_prefect"], M["replay_pristine"], M["battery_k1"]
    print(f"live since {PREFECT}: {lp['days']}/{lp['scheduled_days']} days issued, "
          f"MAE {lp['mae']:.2f} vs naive {lp['naive_recent_mae']:.2f}, "
          f"coverage {lp['coverage']:.1%}")
    print(f"replay {rp['first']}..{rp['last']}: {rp['days']} days, MAE {rp['mae']:.2f} vs naive "
          f"{rp['naive_recent_mae']:.2f} (t={rp['t_stat']:.2f}), coverage {rp['coverage']:.1%}")
    print(f"battery: model {b['model']:.1f}, yesterday {b['naive_recent']:.1f}, last week "
          f"{b['naive_weekly']:.1f}, perfect {b['perfect']:.1f} $/kW-yr")
    print(f"wrote {len(FIGS) * 2} figures to {IMG} and {EVAL / 'metrics.json'}")


if __name__ == "__main__":
    main()
