"""Build the compact JSON bundle embedded in dashboard.html.

Usage: python3 dashboard/build_data.py
Reads repo CSVs, writes dashboard/dashboard_data.json, and if
dashboard/dashboard.html contains the __DATA_JSON__ placeholder (or a
previous injected payload), splices the fresh JSON into it.
"""
import json
import re
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
OUT = Path(__file__).resolve().parent / "dashboard_data.json"

def r2(x):
    return None if pd.isna(x) else round(float(x), 2)

# ---------- latest issued forecast ----------
fc_files = sorted((ROOT / "forecasts").glob("dam_TH_SP15_GEN-APND_????-??-??.csv"))
latest_fc_path = fc_files[-1]
fc = pd.read_csv(latest_fc_path)
fc_date = latest_fc_path.stem.split("_")[-1]

# ---------- actual LMP (hourly, PT) ----------
lmp = pd.read_csv(ROOT / "data/lmp_TH_SP15_GEN-APND.csv", parse_dates=["ts_utc"])
lmp["ts_pt"] = lmp["ts_utc"].dt.tz_convert("America/Los_Angeles")
lmp["date_pt"] = lmp["ts_pt"].dt.strftime("%Y-%m-%d")
lmp["he"] = lmp["ts_pt"].dt.hour + 1

prev_day = (pd.Timestamp(fc_date) - pd.Timedelta(days=1)).strftime("%Y-%m-%d")
prev_actual = lmp[lmp["date_pt"] == prev_day].sort_values("he")

latest = {
    "date": fc_date,
    "issued_at": fc["issued_at_utc"].iloc[0][:16].replace("T", " ") + " UTC",
    "model_gen": fc["model_gen"].iloc[0],
    "he": fc["he_pt"].tolist(),
    "p10": [r2(v) for v in fc["p10"]],
    "p50": [r2(v) for v in fc["p50"]],
    "p90": [r2(v) for v in fc["p90"]],
    "prev_date": prev_day,
    "prev_actual": [r2(v) for v in prev_actual["lmp"]],
}

# ---------- live scorecard (per published day) ----------
sc = pd.read_csv(ROOT / "forecasts/scorecard.csv")
scored_days = []
for d, g in sc.groupby("date"):
    g = g.sort_values("he_pt")
    err = (g["p50"] - g["actual"]).abs()
    cov = ((g["actual"] >= g["p10"]) & (g["actual"] <= g["p90"])).mean()
    scored_days.append({
        "date": d,
        "he": g["he_pt"].tolist(),
        "p10": [r2(v) for v in g["p10"]],
        "p50": [r2(v) for v in g["p50"]],
        "p90": [r2(v) for v in g["p90"]],
        "actual": [r2(v) for v in g["actual"]],
        "mae": r2(err.mean()),
        "coverage": round(float(cov) * 100, 1),
    })
live_mae = r2(pd.concat([pd.Series(d["p50"], dtype=float) for d in scored_days]).sub(
    pd.concat([pd.Series(d["actual"], dtype=float) for d in scored_days]).values).abs().mean())
live_cov = round(sum(
    1 for d in scored_days for p10, p90, a in zip(d["p10"], d["p90"], d["actual"])
    if p10 <= a <= p90) / sum(len(d["he"]) for d in scored_days) * 100, 1)

# ---------- replay backtest (k=1, daily aggregates) ----------
rp = pd.read_csv(ROOT / "forecasts/replay_k1_2026-03-01_2026-07-04.csv")
rp_oos = rp[rp["in_sample"] == 0]
daily = []
for d, g in rp.groupby("date"):
    daily.append({
        "date": d,
        "mae": r2((g["p50"] - g["actual"]).abs().mean()),
        "naive_mae": r2((g["naive"] - g["actual"]).abs().mean()),
        "coverage": round(float(((g["actual"] >= g["p10"]) & (g["actual"] <= g["p90"])).mean()) * 100, 1),
        "actual_mean": r2(g["actual"].mean()),
        "in_sample": int(g["in_sample"].iloc[0]),
    })
replay_summary = {
    "n_days": len(daily),
    "n_days_oos": int(rp_oos["date"].nunique()),
    "mae_oos": r2((rp_oos["p50"] - rp_oos["actual"]).abs().mean()),
    "naive_mae_oos": r2((rp_oos["naive"] - rp_oos["actual"]).abs().mean()),
    "coverage_oos": round(float(((rp_oos["actual"] >= rp_oos["p10"]) & (rp_oos["actual"] <= rp_oos["p90"])).mean()) * 100, 1),
    "start": rp["date"].min(),
    "end": rp["date"].max(),
}

# ---------- features: daily aggregates, last 60 days before fc_date ----------
end = pd.Timestamp(fc_date, tz="America/Los_Angeles") + pd.Timedelta(days=1)
start = end - pd.Timedelta(days=61)

def to_pt(df):
    df = df.copy()
    df["ts_pt"] = df["ts_utc"].dt.tz_convert("America/Los_Angeles")
    df["date_pt"] = df["ts_pt"].dt.strftime("%Y-%m-%d")
    return df[(df["ts_pt"] >= start) & (df["ts_pt"] < end)]

load = to_pt(pd.read_csv(ROOT / "data/load_fc_2da.csv", parse_dates=["ts_utc"]))
ren = to_pt(pd.read_csv(ROOT / "data/ren_fc_dam_SP15.csv", parse_dates=["ts_utc"]))
gas = to_pt(pd.read_csv(ROOT / "data/gas_socal_citygate.csv", parse_dates=["ts_utc"]))
out = to_pt(pd.read_csv(ROOT / "data/outages_daily.csv", parse_dates=["ts_utc"]))
lmp_w = to_pt(lmp.drop(columns=["date_pt"]).rename(columns={}))
wx = pd.read_csv(ROOT / "data/weather_prevrun.csv", parse_dates=["ts_utc"])
wx = to_pt(wx)

feat = pd.DataFrame({"date": sorted(load["date_pt"].unique())}).set_index("date")
feat["load_peak"] = load.groupby("date_pt")["load_fc"].max()
feat["solar_peak"] = ren.groupby("date_pt")["solar_fc"].max()
feat["wind_mean"] = ren.groupby("date_pt")["wind_fc"].mean()
feat["gas"] = gas.groupby("date_pt")["gas"].mean()
feat["outage_mw"] = out.groupby("date_pt")["outage_mw"].mean()
feat["temp_la_max"] = wx.groupby("date_pt")["temperature_2m_previous_day1__los_angeles"].max()
feat["temp_fresno_max"] = wx.groupby("date_pt")["temperature_2m_previous_day1__fresno"].max()
feat["lmp_mean"] = lmp_w.groupby("date_pt")["lmp"].mean()
feat["lmp_peak"] = lmp_w.groupby("date_pt")["lmp"].max()
feat = feat.reset_index()

features_daily = {
    "date": feat["date"].tolist(),
    **{c: [r2(v) for v in feat[c]] for c in feat.columns if c != "date"},
}

# ---------- hourly net-load vs LMP, last 14 days ----------
h_start = end - pd.Timedelta(days=14)
lh = lmp[(lmp["ts_pt"] >= h_start) & (lmp["ts_pt"] < end)].set_index("ts_utc")
loadh = pd.read_csv(ROOT / "data/load_fc_2da.csv", parse_dates=["ts_utc"]).set_index("ts_utc")
renh = pd.read_csv(ROOT / "data/ren_fc_dam_SP15.csv", parse_dates=["ts_utc"]).set_index("ts_utc")
hh = lh.join(loadh).join(renh).dropna(subset=["lmp", "load_fc", "solar_fc", "wind_fc"])
hh["net_load"] = hh["load_fc"] - hh["solar_fc"] - hh["wind_fc"]
hourly = {
    "ts": hh["ts_pt"].dt.strftime("%m-%d %H:%M").tolist(),
    "lmp": [r2(v) for v in hh["lmp"]],
    "net_load": [r2(v) for v in hh["net_load"]],
}

# ---------- permutation importance (from RESULTS.md, full model P50) ----------
importance = [
    {"feature": "net_load_fc", "dmae": 8.28},
    {"feature": "lag_1d", "dmae": 2.73},
    {"feature": "wind_fc", "dmae": 0.53},
    {"feature": "hour_cos", "dmae": 0.23},
    {"feature": "dow", "dmae": 0.14},
    {"feature": "gas_lag1", "dmae": 0.11},
    {"feature": "solar_fc", "dmae": 0.08},
    {"feature": "outage_anom_30d", "dmae": 0.06},
]

data = {
    "node": "TH_SP15_GEN-APND",
    "built_from": "repo data as of latest commit",
    "latest": latest,
    "scored": scored_days,
    "live_mae": live_mae,
    "live_cov": live_cov,
    "replay_daily": daily,
    "replay_summary": replay_summary,
    "features_daily": features_daily,
    "hourly": hourly,
    "importance": importance,
}

OUT.write_text(json.dumps(data, separators=(",", ":")))
print(f"wrote {OUT} ({OUT.stat().st_size/1024:.0f} KB)")

html_path = Path(__file__).resolve().parent / "dashboard.html"
if html_path.exists():
    html = html_path.read_text()
    payload = "window.DATA=" + json.dumps(data, separators=(",", ":"))
    new, n = re.subn(
        r"/\*__DATA__\*/.*?/\*__END_DATA__\*/",
        "/*__DATA__*/" + payload + "/*__END_DATA__*/",
        html, flags=re.S)
    if n:
        html_path.write_text(new)
        print("injected data into dashboard.html")
