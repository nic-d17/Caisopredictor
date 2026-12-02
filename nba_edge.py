#!/usr/bin/env python3
"""NBA betting edge finder: model game outcomes, compare to market odds, surface +EV bets.

Pipeline (mirrors caiso_dam_estimator.py style):

    python nba_edge.py selftest                 # validate math + feature engine, no network
    python nba_edge.py fetch                    # build games+odds dataset (archive + ESPN)
    python nba_edge.py train                    # walk-forward eval, fit + save model bundle
    python nba_edge.py backtest                 # simulate the betting policy vs real closing lines
    python nba_edge.py scan                     # today's edges from live ESPN odds

Markets: moneyline, point spread, game total. Edges are model probability minus the
de-vigged market probability; stakes are fractional Kelly with a hard cap.

Data sources (free, no keys):
  - Historical scores + closing odds 2011-12 .. 2021-22: sportsbookreview archive
    (public GitHub mirror, flancast90/sportsbookreview-scraper).
  - Scores + closing odds 2022-23 .. present, and live odds: ESPN public APIs
    (site.api.espn.com scoreboard, sports.core.api.espn.com odds).
"""

import argparse
import json
import math
import sys
import time
import datetime as dt
from collections import deque
from pathlib import Path
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
import requests

ROOT = Path(__file__).resolve().parent
DATA = ROOT / "data" / "nba"
MODELS = ROOT / "models"
OUT = ROOT / "forecasts"
ET = ZoneInfo("America/New_York")

SBR_URL = ("https://raw.githubusercontent.com/flancast90/sportsbookreview-scraper/"
           "main/data/nba_archive_10Y.json")
ESPN_SCOREBOARD = "https://site.api.espn.com/apis/site/v2/sports/basketball/nba/scoreboard?dates={d}"
ESPN_ODDS = ("https://sports.core.api.espn.com/v2/sports/basketball/leagues/nba/"
             "events/{eid}/competitions/{cid}/odds")
ESPN_SUMMARY = "https://site.api.espn.com/apis/site/v2/sports/basketball/nba/summary?event={eid}"
ESPN_INJURIES = "https://site.api.espn.com/apis/site/v2/sports/basketball/nba/injuries"
ESPN_START = dt.date(2022, 10, 1)  # archive covers through June 2022
UA = {"User-Agent": "Mozilla/5.0 (compatible; research script)"}

TEAMS = {"ATL", "BKN", "BOS", "CHA", "CHI", "CLE", "DAL", "DEN", "DET", "GSW",
         "HOU", "IND", "LAC", "LAL", "MEM", "MIA", "MIL", "MIN", "NOP", "NYK",
         "OKC", "ORL", "PHI", "PHX", "POR", "SAC", "SAS", "TOR", "UTA", "WAS"}

# sportsbookreview archive nicknames -> canonical franchise codes
SBR_TEAMS = {
    "Hawks": "ATL", "Nets": "BKN", "NewJersey": "BKN", "Celtics": "BOS",
    "Hornets": "CHA", "Bulls": "CHI", "Cavaliers": "CLE", "Mavericks": "DAL",
    "Nuggets": "DEN", "Pistons": "DET", "Warriors": "GSW", "Golden State": "GSW",
    "Rockets": "HOU", "Pacers": "IND", "Clippers": "LAC", "LA Clippers": "LAC",
    "Lakers": "LAL", "Grizzlies": "MEM", "Heat": "MIA", "Bucks": "MIL",
    "Timberwolves": "MIN", "Pelicans": "NOP", "Knicks": "NYK", "Thunder": "OKC",
    "Oklahoma City": "OKC", "Magic": "ORL", "Seventysixers": "PHI", "Suns": "PHX",
    "Trailblazers": "POR", "Kings": "SAC", "Spurs": "SAS", "Raptors": "TOR",
    "Jazz": "UTA", "Wizards": "WAS",
    # extra nicknames as ESPN spells them (injuries endpoint team names)
    "Blazers": "POR", "76ers": "PHI",
}
# ESPN abbreviations that differ from canonical
ESPN_TEAMS = {"GS": "GSW", "SA": "SAS", "NO": "NOP", "NY": "NYK", "UTAH": "UTA",
              "WSH": "WAS"}

# first postseason (incl. play-in) date per archive season, to tag playoff games
PLAYOFF_START = {
    2011: "2012-04-28", 2012: "2013-04-20", 2013: "2014-04-19", 2014: "2015-04-18",
    2015: "2016-04-16", 2016: "2017-04-15", 2017: "2018-04-14", 2018: "2019-04-13",
    2019: "2020-08-15", 2020: "2021-05-18", 2021: "2022-04-12",
}

ELO_K = 20.0
ELO_PER_POINT = 28.0  # Elo points per point of scoring margin
ELO_MEAN = 1505.0
ELO_CARRY = 0.75
# forgetting factor for time-varying offensive/defensive strengths
# (opponent-normalized, after Cheng/Dade/Lipman/Mills, "Predicting the
# Betting Line in NBA Games": strengths updated per game with decay,
# each team's scoring judged relative to what the opponent usually allows)
OD_LAMBDA = 0.95

GAME_COLS = ["date", "season", "playoff", "neutral", "home", "away", "home_pts",
             "away_pts", "ml_home", "ml_away", "sp_home", "sp_home_odds",
             "sp_away_odds", "total", "over_odds", "under_odds", "source", "event_id"]

FEATS_WIN = ["elo_diff", "hca", "od_margin", "rest_h", "rest_a", "b2b_h", "b2b_a",
             "form_diff", "playoff"]
FEATS_TOT = ["od_total", "pace_h", "pace_a", "elo_sum", "rest_h", "rest_a", "b2b_h",
             "b2b_a", "league_ma", "playoff"]


# ---------------------------------------------------------------- odds math

def american_to_decimal(a):
    a = float(a)
    if a >= 100:
        return 1.0 + a / 100.0
    if a <= -100:
        return 1.0 + 100.0 / -a
    raise ValueError(f"bad american odds {a}")


def american_to_prob(a):
    return 1.0 / american_to_decimal(a)


def parse_american(s):
    """ESPN string forms: '-110', '+120', 'EVEN', 'OFF', None."""
    if s is None:
        return np.nan
    if isinstance(s, (int, float)):
        return float(s) if abs(float(s)) >= 100 else np.nan
    s = str(s).strip().upper().replace("+", "")
    if s in ("EVEN", "EV"):
        return 100.0
    try:
        v = float(s)
    except ValueError:
        return np.nan
    return v if abs(v) >= 100 else np.nan


def parse_line(s):
    """Spread/total strings: '-2.5', 'PK', '230.5'."""
    if s is None:
        return np.nan
    if isinstance(s, (int, float)):
        return float(s)
    s = str(s).strip().upper().replace("+", "")
    if s in ("PK", "PICK", "EVEN"):
        return 0.0
    try:
        return float(s)
    except ValueError:
        return np.nan


def devig_proportional(odds_a, odds_b):
    """Fair probabilities for a two-way market, multiplicative overround removal."""
    pa, pb = american_to_prob(odds_a), american_to_prob(odds_b)
    s = pa + pb
    return pa / s, pb / s


def devig_power(odds_a, odds_b, tol=1e-10):
    """Power-method de-vig: find k with pa^k + pb^k = 1 (weights longshots more)."""
    pa, pb = american_to_prob(odds_a), american_to_prob(odds_b)
    lo, hi = 1.0, 4.0  # k >= 1 shrinks the overround toward a sum of 1
    for _ in range(200):
        k = 0.5 * (lo + hi)
        s = pa ** k + pb ** k
        if abs(s - 1.0) < tol:
            break
        if s > 1.0:
            lo = k
        else:
            hi = k
    return pa ** k, pb ** k


def kelly_fraction(p, decimal_odds):
    b = decimal_odds - 1.0
    if b <= 0:
        return 0.0
    return max(0.0, (p * b - (1.0 - p)) / b)


def ev_per_unit(p_win, decimal_odds, p_push=0.0):
    """Expected profit of a 1-unit stake; pushes refund the stake."""
    return p_win * (decimal_odds - 1.0) - (1.0 - p_win - p_push)


def _phi(x):
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def _win_push_probs(mu, sigma, threshold):
    """P(win), P(push) for an integer-valued outcome ~ N(mu, sigma) needing
    outcome > threshold; push when outcome == threshold (integer thresholds only)."""
    if sigma <= 0:
        raise ValueError("sigma must be positive")
    if float(threshold).is_integer():
        p_win = 1.0 - _phi((threshold + 0.5 - mu) / sigma)
        p_push = _phi((threshold + 0.5 - mu) / sigma) - _phi((threshold - 0.5 - mu) / sigma)
    else:
        p_win = 1.0 - _phi((threshold - mu) / sigma)
        p_push = 0.0
    return p_win, p_push


def spread_cover_probs(mu_margin, sigma, sp_home):
    """Home covers when margin + sp_home > 0. Returns (p_cover_home, p_push)."""
    return _win_push_probs(mu_margin, sigma, -sp_home)


def total_over_probs(mu_total, sigma, line):
    """Over wins when total > line. Returns (p_over, p_push)."""
    return _win_push_probs(mu_total, sigma, line)


# ---------------------------------------------------------------- settlement

def settle(side, dec, margin, total, sp_home=None, line=None):
    """Profit of a 1-unit stake for a settled bet. side in
    {ml_home, ml_away, sp_home, sp_away, over, under}."""
    if side == "ml_home":
        return dec - 1.0 if margin > 0 else -1.0
    if side == "ml_away":
        return dec - 1.0 if margin < 0 else -1.0
    if side in ("sp_home", "sp_away"):
        v = margin + sp_home
        if v == 0:
            return 0.0
        covered = v > 0
        win = covered if side == "sp_home" else not covered
        return dec - 1.0 if win else -1.0
    if side in ("over", "under"):
        if total == line:
            return 0.0
        over = total > line
        win = over if side == "over" else not over
        return dec - 1.0 if win else -1.0
    raise ValueError(side)


# ---------------------------------------------------------------- data: archive

def fetch_sbr(force=False, verbose=True):
    DATA.mkdir(parents=True, exist_ok=True)
    cache = DATA / "sbr_archive.json"
    if force or not cache.exists():
        print(f"downloading odds archive -> {cache}")
        r = requests.get(SBR_URL, headers=UA, timeout=120)
        r.raise_for_status()
        cache.write_bytes(r.content)
    raw = json.loads(cache.read_text())
    rows, dropped = [], 0
    for rec in raw:
        ht, at = rec.get("home_team"), rec.get("away_team")
        if not isinstance(ht, str) or not isinstance(at, str):
            dropped += 1
            continue
        try:
            home, away = SBR_TEAMS[ht.strip()], SBR_TEAMS[at.strip()]
            d = str(int(rec["date"]))
            date = dt.date(int(d[:4]), int(d[4:6]), int(d[6:8]))
            hp, ap = int(rec["home_final"]), int(rec["away_final"])
        except (KeyError, ValueError, TypeError):
            dropped += 1
            continue
        if hp <= 0 or ap <= 0 or hp == ap:
            dropped += 1
            continue
        season = int(rec["season"])
        ml_h = rec.get("home_close_ml") or np.nan
        ml_a = rec.get("away_close_ml") or np.nan
        if not np.isnan(ml_h) and abs(ml_h) < 100:
            ml_h = np.nan
        if not np.isnan(ml_a) and abs(ml_a) < 100:
            ml_a = np.nan
        sp = rec.get("home_close_spread")
        sp = float(sp) if sp is not None and abs(float(sp)) < 60 else np.nan
        tot = rec.get("close_over_under")
        tot = float(tot) if tot is not None and 120 < float(tot) < 320 else np.nan
        # the archive mis-years the 2019-20 restart (no NBA games existed in
        # Aug-mid-Oct 2019; the bubble ran Jul 30 - Oct 11, 2020): shift a year
        if season == 2019 and dt.date(2019, 8, 1) <= date <= dt.date(2019, 10, 20):
            date = date.replace(year=2020)
        playoff = str(date) >= PLAYOFF_START.get(season, "9999")
        # 2019-20 restart happened in the Orlando bubble: no real home court
        neutral = dt.date(2020, 7, 30) <= date <= dt.date(2020, 10, 11)
        rows.append({
            "date": str(date), "season": season, "playoff": playoff, "neutral": neutral,
            "home": home, "away": away, "home_pts": hp, "away_pts": ap,
            "ml_home": ml_h, "ml_away": ml_a,
            # archive stores no spread/total prices; standard -110 assumed
            "sp_home": sp, "sp_home_odds": -110.0 if not np.isnan(sp) else np.nan,
            "sp_away_odds": -110.0 if not np.isnan(sp) else np.nan,
            "total": tot, "over_odds": -110.0 if not np.isnan(tot) else np.nan,
            "under_odds": -110.0 if not np.isnan(tot) else np.nan,
            "source": "sbr", "event_id": "",
        })
    df = pd.DataFrame(rows)[GAME_COLS]
    if verbose:
        print(f"archive: {len(df)} games, seasons {df.season.min()}-{df.season.max()}, "
              f"{dropped} corrupt rows dropped")
    return df


# ---------------------------------------------------------------- data: ESPN

def _get_json(session, url, tries=4):
    for i in range(tries):
        try:
            r = session.get(url, headers=UA, timeout=25)
            if r.status_code == 200:
                return r.json()
            if r.status_code == 404:
                return None
        except requests.RequestException:
            pass
        time.sleep(2 ** i)
    return None


def season_of_date(d):
    # 2019-20 (bubble) ran into Oct 2020; 2020-21 started Dec 2020
    if d.year == 2020 and d <= dt.date(2020, 10, 15):
        return 2019
    return d.year if d.month >= 8 else d.year - 1


def _parse_scoreboard_events(js):
    out = []
    for e in (js or {}).get("events", []):
        try:
            season_type = int((e.get("season") or {}).get("type", 0))
            comp = e["competitions"][0]
            status = comp["status"]["type"]["name"]
            try:
                date_utc = dt.datetime.strptime(e["date"], "%Y-%m-%dT%H:%MZ").replace(
                    tzinfo=dt.timezone.utc)
            except ValueError:
                date_utc = dt.datetime.fromisoformat(e["date"].replace("Z", "+00:00"))
            date_et = date_utc.astimezone(ET).date()
            home = away = None
            hp = ap = None
            for c in comp["competitors"]:
                ab = c["team"].get("abbreviation", "")
                code = ESPN_TEAMS.get(ab, ab)
                if code not in TEAMS:
                    home = away = None
                    break
                score = int(c["score"]) if str(c.get("score", "")).isdigit() else None
                if c["homeAway"] == "home":
                    home, hp = code, score
                else:
                    away, ap = code, score
            if home is None or away is None:
                continue  # all-star, international exhibitions, etc.
            out.append({
                "event_id": str(e["id"]), "comp_id": str(comp["id"]),
                "date": str(date_et), "season": season_of_date(date_et),
                "season_type": season_type, "playoff": season_type in (3, 5),
                "neutral": bool(comp.get("neutralSite")),
                "home": home, "away": away, "home_pts": hp, "away_pts": ap,
                "status": status,
            })
        except (KeyError, ValueError, IndexError):
            continue
    return out


def fetch_espn_games(verbose=True):
    """Incrementally pull completed regular/postseason games since ESPN_START."""
    DATA.mkdir(parents=True, exist_ok=True)
    csv_path = DATA / "espn_games.csv"
    meta_path = DATA / "espn_meta.json"
    prev = pd.read_csv(csv_path, dtype={"event_id": str, "comp_id": str}) \
        if csv_path.exists() else pd.DataFrame()
    start = ESPN_START
    if meta_path.exists():
        start = dt.date.fromisoformat(json.loads(meta_path.read_text())["last_date"])
    today_et = dt.datetime.now(ET).date()
    end = today_et  # fetch through today; only FINAL games are kept
    if start > end:
        return prev
    sess = requests.Session()
    rows, day = [], start
    n_days = (end - start).days + 1
    if verbose:
        print(f"ESPN scoreboard: {start} .. {end} ({n_days} days)")
    i, fail_day = 0, None
    while day <= end:
        js = _get_json(sess, ESPN_SCOREBOARD.format(d=day.strftime("%Y%m%d")))
        if js is None:
            fail_day = day
            print(f"  warning: scoreboard fetch failed at {day}; next run resumes there")
            break
        for ev in _parse_scoreboard_events(js):
            if ev["status"] == "STATUS_FINAL" and ev["season_type"] in (2, 3, 5) \
                    and ev["home_pts"] is not None and ev["away_pts"] is not None \
                    and ev["home_pts"] != ev["away_pts"]:
                rows.append(ev)
        i += 1
        if verbose and i % 100 == 0:
            print(f"  ... {day} ({i}/{n_days} days, {len(rows)} new games)")
        time.sleep(0.15)
        day += dt.timedelta(days=1)
    new = pd.DataFrame(rows)
    allg = pd.concat([prev, new], ignore_index=True) if len(new) else prev
    if len(allg):
        allg = allg.drop_duplicates(subset="event_id", keep="last") \
                   .sort_values(["date", "event_id"]).reset_index(drop=True)
        allg.to_csv(csv_path, index=False)
    # resume from yesterday so late finals on the boundary day are re-checked;
    # on a mid-run failure, resume at the failed day instead
    resume = fail_day if fail_day else max(start, end - dt.timedelta(days=1))
    meta_path.write_text(json.dumps({"last_date": str(resume)}))
    if verbose:
        print(f"ESPN games cached: {len(allg)} total ({len(new)} new)")
    return allg


PROVIDER_PRIORITY = ["ESPN BET", "DraftKings", "Caesars Sportsbook", "MGM",
                     "consensus", "Unibet", "SugarHouse"]


def parse_odds_items(items):
    """Pick the best provider and extract ML/spread/total with prices.
    Prefers the provider's close block (populated once a game finishes), falls
    back to current values (which for upcoming games are the live lines)."""
    def rank(it):
        name = (it.get("provider") or {}).get("name", "")
        return PROVIDER_PRIORITY.index(name) if name in PROVIDER_PRIORITY else 99

    for it in sorted(items or [], key=rank):
        h, a = it.get("homeTeamOdds") or {}, it.get("awayTeamOdds") or {}
        hc, ac = h.get("close") or {}, a.get("close") or {}
        tc = it.get("close") or {}
        ml_h = parse_american((hc.get("moneyLine") or {}).get("american"))
        ml_a = parse_american((ac.get("moneyLine") or {}).get("american"))
        if np.isnan(ml_h) or np.isnan(ml_a):
            ml_h = parse_american(h.get("moneyLine"))
            ml_a = parse_american(a.get("moneyLine"))
        # some seasons store the spread PRICE in close.pointSpread, so validate
        # the magnitude and fall back to the top-level line fields
        sp_h = parse_line((hc.get("pointSpread") or {}).get("american"))
        if np.isnan(sp_h) or abs(sp_h) > 35:
            sp_h = parse_line(it.get("spread"))  # top-level spread is the home line
        if not np.isnan(sp_h) and abs(sp_h) > 35:
            sp_h = np.nan
        sp_h_odds = parse_american((hc.get("spread") or {}).get("american"))
        sp_a_odds = parse_american((ac.get("spread") or {}).get("american"))
        if np.isnan(sp_h_odds) or np.isnan(sp_a_odds):
            sp_h_odds = parse_american(h.get("spreadOdds"))
            sp_a_odds = parse_american(a.get("spreadOdds"))
        tot = parse_line((tc.get("total") or {}).get("american"))
        if np.isnan(tot) or not 150 <= tot <= 320:
            tot = parse_line(it.get("overUnder"))
        if not np.isnan(tot) and not 150 <= tot <= 320:
            tot = np.nan
        o_odds = parse_american((tc.get("over") or {}).get("american"))
        u_odds = parse_american((tc.get("under") or {}).get("american"))
        if np.isnan(o_odds) or np.isnan(u_odds):
            o_odds = parse_american(it.get("overOdds"))
            u_odds = parse_american(it.get("underOdds"))
        got_ml = not (np.isnan(ml_h) or np.isnan(ml_a))
        got_sp = not np.isnan(sp_h)
        if got_ml or got_sp:
            return {
                "provider": (it.get("provider") or {}).get("name", "?"),
                "ml_home": ml_h, "ml_away": ml_a,
                "sp_home": sp_h, "sp_home_odds": sp_h_odds, "sp_away_odds": sp_a_odds,
                "total": tot, "over_odds": o_odds, "under_odds": u_odds,
            }
    return None


def parse_open_items(items):
    """Opening lines from the best provider's open block (validated ranges)."""
    def rank(it):
        name = (it.get("provider") or {}).get("name", "")
        return PROVIDER_PRIORITY.index(name) if name in PROVIDER_PRIORITY else 99

    for it in sorted(items or [], key=rank):
        h, a = it.get("homeTeamOdds") or {}, it.get("awayTeamOdds") or {}
        ho, to = h.get("open") or {}, it.get("open") or {}
        ao = a.get("open") or {}
        sp = parse_line((ho.get("pointSpread") or {}).get("american"))
        if not np.isnan(sp) and abs(sp) > 35:
            sp = np.nan
        tot = parse_line((to.get("total") or {}).get("american"))
        if not np.isnan(tot) and not 150 <= tot <= 320:
            tot = np.nan
        ml_h = parse_american((ho.get("moneyLine") or {}).get("american"))
        ml_a = parse_american((ao.get("moneyLine") or {}).get("american"))
        if not (np.isnan(sp) and np.isnan(tot)):
            return {"provider": (it.get("provider") or {}).get("name", "?"),
                    "open_sp": sp, "open_tot": tot,
                    "open_ml_home": ml_h, "open_ml_away": ml_a}
    return None


def fetch_espn_open(games, verbose=True, limit=None):
    """Backfill OPENING lines for cached ESPN games (separate cache)."""
    csv_path = DATA / "espn_open.csv"
    prev = pd.read_csv(csv_path, dtype={"event_id": str}) if csv_path.exists() \
        else pd.DataFrame(columns=["event_id"])
    have = set(prev["event_id"].astype(str))
    todo = games[~games["event_id"].astype(str).isin(have)]
    if limit:
        todo = todo.head(limit)
    if not len(todo):
        if verbose:
            print(f"ESPN opening lines cached: {len(prev)}")
        return prev
    if verbose:
        print(f"ESPN opening-line backfill: {len(todo)} events "
              f"(~{len(todo) * 0.35 / 60:.0f} min)")
    sess = requests.Session()
    rows = []
    for i, r in enumerate(todo.itertuples(), 1):
        js = _get_json(sess, ESPN_ODDS.format(eid=r.event_id, cid=r.comp_id))
        parsed = parse_open_items((js or {}).get("items"))
        row = {"event_id": str(r.event_id)}
        row.update(parsed or {"provider": "none"})
        rows.append(row)
        if i % 50 == 0:
            prev = pd.concat([prev, pd.DataFrame(rows)], ignore_index=True)
            prev.to_csv(csv_path, index=False)
            rows = []
            if verbose and i % 500 == 0:
                print(f"  ... {i}/{len(todo)}")
        time.sleep(0.15)
    if rows:
        prev = pd.concat([prev, pd.DataFrame(rows)], ignore_index=True)
    prev = prev.drop_duplicates(subset="event_id", keep="last")
    prev.to_csv(csv_path, index=False)
    if verbose:
        ok = (prev["provider"] != "none").sum()
        print(f"ESPN opening lines cached: {len(prev)}, {ok} usable")
    return prev


def fetch_espn_odds(games, verbose=True, limit=None):
    """Backfill closing odds for every cached ESPN game not yet in espn_odds.csv."""
    csv_path = DATA / "espn_odds.csv"
    prev = pd.read_csv(csv_path, dtype={"event_id": str}) if csv_path.exists() \
        else pd.DataFrame(columns=["event_id"])
    have = set(prev["event_id"].astype(str))
    todo = games[~games["event_id"].astype(str).isin(have)]
    if limit:
        todo = todo.head(limit)
    if not len(todo):
        if verbose:
            print(f"ESPN odds cached: {len(prev)} (nothing to backfill)")
        return prev
    if verbose:
        print(f"ESPN odds backfill: {len(todo)} events (~{len(todo) * 0.3 / 60:.0f} min)")
    sess = requests.Session()
    rows = []
    for i, r in enumerate(todo.itertuples(), 1):
        js = _get_json(sess, ESPN_ODDS.format(eid=r.event_id, cid=r.comp_id))
        parsed = parse_odds_items((js or {}).get("items"))
        row = {"event_id": str(r.event_id)}
        row.update(parsed or {"provider": "none"})
        rows.append(row)
        if i % 50 == 0:
            # checkpoint so an interrupted backfill resumes where it stopped
            prev = pd.concat([prev, pd.DataFrame(rows)], ignore_index=True)
            prev.to_csv(csv_path, index=False)
            rows = []
            if verbose and (i % 500 == 0):
                print(f"  ... {i}/{len(todo)}")
        time.sleep(0.15)
    if rows:
        prev = pd.concat([prev, pd.DataFrame(rows)], ignore_index=True)
    prev = prev.drop_duplicates(subset="event_id", keep="last")
    prev.to_csv(csv_path, index=False)
    if verbose:
        ok = (prev["provider"] != "none").sum()
        print(f"ESPN odds cached: {len(prev)} events, {ok} with usable lines")
    return prev


def _parse_box(js, event_id):
    """Player rows from an ESPN game summary: who played and produced what."""
    rows = []
    for tb in (js or {}).get("boxscore", {}).get("players", []):
        ab = tb.get("team", {}).get("abbreviation", "")
        team = ESPN_TEAMS.get(ab, ab)
        if team not in TEAMS:
            continue
        stats = (tb.get("statistics") or [{}])[0]
        keys = stats.get("keys", [])
        idx = {k: i for i, k in enumerate(keys)}

        def val(arr, key):
            i = idx.get(key)
            return arr[i] if i is not None and i < len(arr) else ""

        for a in stats.get("athletes", []):
            ath = a.get("athlete", {})
            arr = a.get("stats") or []
            dnp = bool(a.get("didNotPlay")) or not arr
            try:
                mins = 0 if dnp else int(float(str(val(arr, "minutes")).split(":")[0] or 0))
            except ValueError:
                mins = 0
            try:
                pts = 0 if dnp else int(float(val(arr, "points") or 0))
            except ValueError:
                pts = 0
            fg = str(val(arr, "fieldGoalsMade-fieldGoalsAttempted") or "0-0")
            tp = str(val(arr, "threePointFieldGoalsMade-threePointFieldGoalsAttempted")
                     or "0-0")
            try:
                fgm, fga = (int(x) for x in fg.split("-"))
                tpm, _tpa = (int(x) for x in tp.split("-"))
            except ValueError:
                fgm = fga = tpm = 0
            rows.append({"event_id": str(event_id), "team": team,
                         "pid": str(ath.get("id", "")),
                         "name": ath.get("displayName", ""),
                         "min": mins, "pts": pts, "fgm": fgm, "fga": fga,
                         "tpm": tpm, "played": int(not dnp and mins > 0)})
    return rows


def fetch_espn_box(games, verbose=True, limit=None):
    """Backfill per-game player box scores for cached ESPN games."""
    csv_path = DATA / "espn_box.csv"
    prev = pd.read_csv(csv_path, dtype={"event_id": str, "pid": str}) \
        if csv_path.exists() else pd.DataFrame(columns=["event_id"])
    have = set(prev["event_id"].astype(str))
    todo = games[~games["event_id"].astype(str).isin(have)]
    if limit:
        todo = todo.head(limit)
    if not len(todo):
        if verbose:
            print(f"ESPN box scores cached: {prev.event_id.nunique()} games")
        return prev
    if verbose:
        print(f"ESPN box-score backfill: {len(todo)} games "
              f"(~{len(todo) * 0.35 / 60:.0f} min)")
    sess = requests.Session()
    rows = []
    for i, r in enumerate(todo.itertuples(), 1):
        js = _get_json(sess, ESPN_SUMMARY.format(eid=r.event_id))
        got = _parse_box(js, r.event_id)
        # record a stub so permanently box-less games aren't refetched forever
        rows.extend(got or [{"event_id": str(r.event_id), "team": "", "pid": "",
                             "name": "", "min": 0, "pts": 0, "fgm": 0, "fga": 0,
                             "tpm": 0, "played": 0}])
        if i % 50 == 0:
            prev = pd.concat([prev, pd.DataFrame(rows)], ignore_index=True)
            prev.to_csv(csv_path, index=False)
            rows = []
            if verbose and i % 500 == 0:
                print(f"  ... {i}/{len(todo)}")
        time.sleep(0.15)
    if rows:
        prev = pd.concat([prev, pd.DataFrame(rows)], ignore_index=True)
    prev.to_csv(csv_path, index=False)
    if verbose:
        print(f"ESPN box scores cached: {prev.event_id.nunique()} games, "
              f"{len(prev)} player rows")
    return prev


TEAMSTAT_KEYS = {
    "fieldGoalsMade-fieldGoalsAttempted": ("fgm", "fga"),
    "threePointFieldGoalsMade-threePointFieldGoalsAttempted": ("tpm", "tpa"),
    "freeThrowsMade-freeThrowsAttempted": ("ftm", "fta"),
}
TEAMSTAT_SINGLE = {"offensiveRebounds": "oreb", "defensiveRebounds": "dreb",
                   "totalTurnovers": "tov", "fastBreakPoints": "fb",
                   "pointsInPaint": "pip", "assists": "ast"}


def _parse_teamstats(js, event_id):
    rows = []
    for tb in (js or {}).get("boxscore", {}).get("teams", []):
        ab = tb.get("team", {}).get("abbreviation", "")
        team = ESPN_TEAMS.get(ab, ab)
        if team not in TEAMS:
            continue
        row = {"event_id": str(event_id), "team": team}
        for s in tb.get("statistics", []):
            nm, dv = s.get("name", ""), str(s.get("displayValue", ""))
            if nm in TEAMSTAT_KEYS:
                try:
                    a, b = dv.split("-")
                    k1, k2 = TEAMSTAT_KEYS[nm]
                    row[k1], row[k2] = int(a), int(b)
                except ValueError:
                    pass
            elif nm in TEAMSTAT_SINGLE:
                try:
                    row[TEAMSTAT_SINGLE[nm]] = int(float(dv))
                except ValueError:
                    pass
        if "fga" in row:
            rows.append(row)
    return rows


def fetch_espn_teamstats(games, verbose=True, limit=None):
    """Backfill team-level box statistics (Four Factors inputs + pace)."""
    csv_path = DATA / "espn_teamstats.csv"
    prev = pd.read_csv(csv_path, dtype={"event_id": str}) if csv_path.exists() \
        else pd.DataFrame(columns=["event_id"])
    have = set(prev["event_id"].astype(str))
    todo = games[~games["event_id"].astype(str).isin(have)]
    if limit:
        todo = todo.head(limit)
    if not len(todo):
        if verbose:
            print(f"ESPN team stats cached: {prev.event_id.nunique()} games")
        return prev
    if verbose:
        print(f"ESPN team-stats backfill: {len(todo)} games "
              f"(~{len(todo) * 0.35 / 60:.0f} min)")
    sess = requests.Session()
    rows = []
    for i, r in enumerate(todo.itertuples(), 1):
        js = _get_json(sess, ESPN_SUMMARY.format(eid=r.event_id))
        got = _parse_teamstats(js, r.event_id)
        rows.extend(got or [{"event_id": str(r.event_id), "team": ""}])
        if i % 50 == 0:
            prev = pd.concat([prev, pd.DataFrame(rows)], ignore_index=True)
            prev.to_csv(csv_path, index=False)
            rows = []
            if verbose and i % 500 == 0:
                print(f"  ... {i}/{len(todo)}")
        time.sleep(0.15)
    if rows:
        prev = pd.concat([prev, pd.DataFrame(rows)], ignore_index=True)
    prev = prev.drop_duplicates(subset=["event_id", "team"], keep="last")
    prev.to_csv(csv_path, index=False)
    if verbose:
        print(f"ESPN team stats cached: {prev.event_id.nunique()} games")
    return prev


def fetch_injuries(verbose=True):
    """Current league injury list: team -> [(player name, status)]."""
    sess = requests.Session()
    js = _get_json(sess, ESPN_INJURIES)
    out = {}
    for t in (js or {}).get("injuries", []):
        name = t.get("displayName", "")
        code = SBR_TEAMS.get(name.split()[-1]) if name else None
        if code is None:
            continue
        out[code] = [((i.get("athlete") or {}).get("displayName", ""),
                      i.get("status", "")) for i in t.get("injuries", [])]
    if verbose:
        n = sum(len(v) for v in out.values())
        print(f"injury report: {n} listed players across {len(out)} teams")
    return out


def build_dataset(verbose=True):
    """Merge archive + ESPN into data/nba/games.csv (canonical table)."""
    sbr = fetch_sbr(verbose=verbose)
    eg = fetch_espn_games(verbose=verbose)
    eo = fetch_espn_odds(eg, verbose=verbose)
    eg = eg.merge(eo.drop(columns=["provider"], errors="ignore"), on="event_id", how="left")
    eg["source"] = "espn"
    for c in GAME_COLS:
        if c not in eg.columns:
            eg[c] = np.nan
    games = pd.concat([sbr, eg[GAME_COLS]], ignore_index=True)
    games = games.sort_values(["date", "home"]).reset_index(drop=True)
    games.to_csv(DATA / "games.csv", index=False)
    if verbose:
        cov = games.groupby("season").agg(
            n=("home", "size"),
            ml=("ml_home", lambda s: f"{s.notna().mean():.0%}"),
            spread=("sp_home", lambda s: f"{s.notna().mean():.0%}"),
            total=("total", lambda s: f"{s.notna().mean():.0%}"))
        print("\nseason coverage (games / odds availability):")
        print(cov.to_string())
        print(f"\nwrote {DATA / 'games.csv'} ({len(games)} games)")
    return games


def load_games():
    p = DATA / "games.csv"
    if not p.exists():
        sys.exit("no dataset: run `python nba_edge.py fetch` first")
    g = pd.read_csv(p, dtype={"event_id": str})
    g["playoff"] = g["playoff"].astype(bool)
    g["neutral"] = g["neutral"].astype(bool)
    return g


# ---------------------------------------------------------------- features

class FeatureEngine:
    """Chronological Elo + form/rest state. pregame() must be called before
    update() for the same game; both at training time and at scan time the
    exact same code path produces the features, so there is no train/serve skew.
    """

    def __init__(self):
        self.elo = {}
        self.team_season = {}
        self.logs = {}        # team -> deque of (margin, pts_for, pts_against)
        self.last_date = {}   # team -> date of last game
        self.league_ma = 200.0  # EWMA of game totals (era pace drift)
        self.hca_ma = 2.8       # EWMA of home margin (home-court advantage drift)
        self.off = {}           # team -> offensive strength (1.0 = league average)
        self.dfn = {}           # team -> defensive strength (1.0 = league average;
                                #         above 1 means concedes more than average)

    def _roll(self, team, season):
        if team not in self.elo:
            self.elo[team] = 1500.0
            self.off[team] = 1.0
            self.dfn[team] = 1.0
            self.logs[team] = deque(maxlen=15)
            self.team_season[team] = season
            return
        if self.team_season.get(team) != season:
            # season turnover: regress ratings to mean, reset form
            self.elo[team] = ELO_CARRY * self.elo.get(team, 1500.0) \
                + (1 - ELO_CARRY) * ELO_MEAN
            self.off[team] = ELO_CARRY * self.off.get(team, 1.0) + (1 - ELO_CARRY)
            self.dfn[team] = ELO_CARRY * self.dfn.get(team, 1.0) + (1 - ELO_CARRY)
            self.logs[team] = deque(maxlen=15)
            self.team_season[team] = season

    def _rest(self, team, date):
        last = self.last_date.get(team)
        if last is None:
            return 7.0
        return float(min((date - last).days, 10))

    def _form(self, team):
        lg = list(self.logs.get(team, []))[-10:]
        if not lg:
            return 0.0
        return sum(m for m, _, _ in lg) / max(len(lg), 5.0)

    def _pace(self, team):
        lg = self.logs.get(team, [])
        s = sum(pf + pa for _, pf, pa in lg)
        return (s + 5.0 * self.league_ma) / (len(lg) + 5.0)

    def _expected_pts(self, home, away):
        """Opponent-normalized score expectations from time-varying O/D
        strengths: a team's scoring scales with its offense times what the
        opponent's defense usually concedes."""
        lg = self.league_ma / 2.0
        exp_h = lg * self.off[home] * self.dfn[away]
        exp_a = lg * self.off[away] * self.dfn[home]
        return exp_h, exp_a

    def pregame(self, date, season, home, away, playoff, neutral):
        self._roll(home, season)
        self._roll(away, season)
        eh = self.elo.setdefault(home, 1500.0)
        ea = self.elo.setdefault(away, 1500.0)
        hadv = 0.0 if neutral else self.hca_ma * ELO_PER_POINT
        rest_h, rest_a = self._rest(home, date), self._rest(away, date)
        exp_h, exp_a = self._expected_pts(home, away)
        return {
            "elo_h": eh, "elo_a": ea,
            "elo_diff": eh - ea + hadv, "elo_sum": eh + ea,
            "od_margin": exp_h - exp_a, "od_total": exp_h + exp_a,
            "rest_h": rest_h, "rest_a": rest_a,
            "b2b_h": float(rest_h <= 1), "b2b_a": float(rest_a <= 1),
            "form_diff": self._form(home) - self._form(away),
            "pace_h": self._pace(home), "pace_a": self._pace(away),
            "league_ma": self.league_ma, "playoff": float(playoff),
            "hca": 0.0 if neutral else self.hca_ma,
        }

    def update(self, date, season, home, away, home_pts, away_pts, neutral):
        eh, ea = self.elo[home], self.elo[away]
        hadv = 0.0 if neutral else self.hca_ma * ELO_PER_POINT
        margin = home_pts - away_pts
        exp_h = 1.0 / (1.0 + 10.0 ** (-(eh - ea + hadv) / 400.0))
        winner_diff = (eh - ea + hadv) if margin > 0 else (ea - eh - hadv)
        mov_mult = ((abs(margin) + 3.0) ** 0.8) / (7.5 + 0.006 * winner_diff)
        delta = ELO_K * mov_mult * ((1.0 if margin > 0 else 0.0) - exp_h)
        self.elo[home] = eh + delta
        self.elo[away] = ea - delta
        self.logs.setdefault(home, deque(maxlen=15)).append((margin, home_pts, away_pts))
        self.logs.setdefault(away, deque(maxlen=15)).append((-margin, away_pts, home_pts))
        self.last_date[home] = date
        self.last_date[away] = date
        # O/D strengths: judge each side's scoring against what the opponent's
        # pre-game ratings said to expect, then decay (forgetting factor)
        lg = self.league_ma / 2.0
        oh, oa = self.off[home], self.off[away]
        dh, da = self.dfn[home], self.dfn[away]
        self.off[home] = OD_LAMBDA * oh + (1 - OD_LAMBDA) * home_pts / (lg * da)
        self.off[away] = OD_LAMBDA * oa + (1 - OD_LAMBDA) * away_pts / (lg * dh)
        self.dfn[home] = OD_LAMBDA * dh + (1 - OD_LAMBDA) * away_pts / (lg * oa)
        self.dfn[away] = OD_LAMBDA * da + (1 - OD_LAMBDA) * home_pts / (lg * oh)
        self.league_ma += 0.005 * ((home_pts + away_pts) - self.league_ma)
        if not neutral:
            self.hca_ma += 0.002 * (margin - self.hca_ma)


BOX_FEATS = ["miss_h", "miss_a", "efg_h", "efg_a", "efg_d_h", "efg_d_a", "has_box"]


class BoxEngine:
    """Player availability and team shooting quality from box scores.

    Training uses actual participation (who sat that night), which the market
    knows by tip through public injury reports; live scanning uses the ESPN
    injury list, so surprise scratches are the residual blind spot either way.
    """

    P_ALPHA = 0.15   # EWMA for a player's per-game points and minutes
    E_ALPHA = 0.10   # EWMA for team effective FG%

    def __init__(self):
        self.pval = {}    # pid -> EWMA points per game played
        self.pmin = {}    # pid -> EWMA minutes per game played
        self.rosters = {} # team -> deque of recent game rosters (sets of pid)
        self.efg = {}     # team -> EWMA offensive eFG%
        self.efg_d = {}   # team -> EWMA eFG% conceded
        self.names = {}   # (team, lowercased player name) -> pid

    def rotation(self, team):
        """Players in >=2 of the team's last 5 games averaging >=12 minutes."""
        rosters = list(self.rosters.get(team, []))[-5:]
        if len(rosters) < 2:
            return set()
        counts = {}
        for r in rosters:
            for p in r:
                counts[p] = counts.get(p, 0) + 1
        return {p for p, c in counts.items()
                if c >= 2 and self.pmin.get(p, 0.0) >= 12.0}

    def missing_value(self, team, absent_pids):
        """Points of EWMA production the absent rotation players represent."""
        out = self.rotation(team) & set(absent_pids)
        return min(sum(self.pval.get(p, 0.0) for p in out), 60.0)

    def absent_from_injuries(self, team, injury_list):
        """Map 'Out' players on the live injury report to known pids."""
        pids = []
        for name, status in injury_list or []:
            if status != "Out":
                continue
            pid = self.names.get((team, name.strip().lower()))
            if pid:
                pids.append(pid)
        return pids

    def pregame(self, home, away, absent_h, absent_a):
        ready = all(len(self.rosters.get(t, [])) >= 3 for t in (home, away))
        if not ready:
            return {"miss_h": 0.0, "miss_a": 0.0, "efg_h": 0.5, "efg_a": 0.5,
                    "efg_d_h": 0.5, "efg_d_a": 0.5, "has_box": 0.0}
        return {"miss_h": self.missing_value(home, absent_h),
                "miss_a": self.missing_value(away, absent_a),
                "efg_h": self.efg.get(home, 0.5),
                "efg_a": self.efg.get(away, 0.5),
                "efg_d_h": self.efg_d.get(home, 0.5),
                "efg_d_a": self.efg_d.get(away, 0.5),
                "has_box": 1.0}

    def update(self, team_rows_by_team):
        """team_rows_by_team: {team: [player row dicts]} for one game."""
        teams = list(team_rows_by_team)
        agg = {}
        for team, rows in team_rows_by_team.items():
            played = set()
            fgm = fga = tpm = 0
            for r in rows:
                pid = str(r["pid"])
                if not pid:
                    continue
                self.names[(team, str(r["name"]).strip().lower())] = pid
                if r["played"]:
                    played.add(pid)
                    a = self.P_ALPHA
                    self.pval[pid] = (1 - a) * self.pval.get(pid, float(r["pts"])) \
                        + a * float(r["pts"])
                    self.pmin[pid] = (1 - a) * self.pmin.get(pid, float(r["min"])) \
                        + a * float(r["min"])
                    fgm += r["fgm"]; fga += r["fga"]; tpm += r["tpm"]
            self.rosters.setdefault(team, deque(maxlen=5)).append(played)
            agg[team] = (fgm + 0.5 * tpm) / fga if fga > 0 else None
        if len(teams) == 2:
            for t, opp in (teams, reversed(teams)):
                e = self.E_ALPHA
                if agg.get(t) is not None:
                    self.efg[t] = (1 - e) * self.efg.get(t, agg[t]) + e * agg[t]
                if agg.get(opp) is not None:
                    self.efg_d[t] = (1 - e) * self.efg_d.get(t, agg[opp]) + e * agg[opp]


def load_box():
    p = DATA / "espn_box.csv"
    if not p.exists():
        return None
    box = pd.read_csv(p, dtype={"event_id": str, "pid": str})
    return box[box.team != ""]


def attach_box_features(feats, box, return_engine=False):
    """Add availability/eFG% features to the games frame, chronologically."""
    eng = BoxEngine()
    by_event = {}
    if box is not None and len(box):
        for eid, d in box.groupby("event_id"):
            by_event[str(eid)] = {t: rows.to_dict("records")
                                  for t, rows in d.groupby("team")}
    out = []
    for r in feats.itertuples():
        game = by_event.get(str(r.event_id)) if isinstance(r.event_id, str) else None
        if game and r.home in game and r.away in game:
            absent_h = [str(x["pid"]) for x in game[r.home] if not x["played"]]
            absent_a = [str(x["pid"]) for x in game[r.away] if not x["played"]]
            out.append(eng.pregame(r.home, r.away, absent_h, absent_a))
            eng.update({r.home: game[r.home], r.away: game[r.away]})
        else:
            out.append({"miss_h": 0.0, "miss_a": 0.0, "efg_h": 0.5, "efg_a": 0.5,
                        "efg_d_h": 0.5, "efg_d_a": 0.5, "has_box": 0.0})
    res = pd.concat([feats.reset_index(drop=True), pd.DataFrame(out)], axis=1)
    return (res, eng) if return_engine else res


def compute_features(games, return_engine=False):
    eng = FeatureEngine()
    rows = []
    for r in games.itertuples():
        date = dt.date.fromisoformat(r.date)
        f = eng.pregame(date, r.season, r.home, r.away, r.playoff, r.neutral)
        rows.append(f)
        eng.update(date, r.season, r.home, r.away, int(r.home_pts), int(r.away_pts),
                   r.neutral)
    # the engine's dict carries its own 'playoff'; the games frame already has it
    feats = pd.concat([games.reset_index(drop=True),
                       pd.DataFrame(rows).drop(columns=["playoff"])], axis=1)
    feats["playoff"] = feats["playoff"].astype(float)
    feats["margin"] = feats.home_pts - feats.away_pts
    feats["total_pts"] = feats.home_pts + feats.away_pts
    feats["home_win"] = (feats.margin > 0).astype(int)
    return (feats, eng) if return_engine else feats


# ---------------------------------------------------------------- models

def _make_models():
    from sklearn.linear_model import LogisticRegression, Ridge
    from sklearn.pipeline import make_pipeline
    from sklearn.preprocessing import StandardScaler
    clf = make_pipeline(StandardScaler(), LogisticRegression(C=1.0, max_iter=2000))
    reg_m = make_pipeline(StandardScaler(), Ridge(alpha=1.0))
    reg_t = make_pipeline(StandardScaler(), Ridge(alpha=1.0))
    return clf, reg_m, reg_t


def fit_models(train):
    clf, reg_m, reg_t = _make_models()
    clf.fit(train[FEATS_WIN], train["home_win"])
    reg_m.fit(train[FEATS_WIN], train["margin"])
    reg_t.fit(train[FEATS_TOT], train["total_pts"])
    sigma_m = float((train["margin"] - reg_m.predict(train[FEATS_WIN])).std())
    sigma_t = float((train["total_pts"] - reg_t.predict(train[FEATS_TOT])).std())
    return {"clf": clf, "reg_m": reg_m, "reg_t": reg_t,
            "sigma_m": sigma_m, "sigma_t": sigma_t}


def predict_models(b, X):
    return {
        "p_home": b["clf"].predict_proba(X[FEATS_WIN])[:, 1],
        "mu_margin": b["reg_m"].predict(X[FEATS_WIN]),
        "mu_total": b["reg_t"].predict(X[FEATS_TOT]),
        "sigma_m": b["sigma_m"], "sigma_t": b["sigma_t"],
    }


def walk_forward(feats, min_train_seasons=3, verbose=False):
    """Per-season out-of-sample predictions: for each test season, models are fit
    only on strictly earlier seasons. Returns feats subset with prediction cols."""
    seasons = sorted(feats.season.unique())
    out = []
    for s in seasons[min_train_seasons:]:
        tr = feats[feats.season < s]
        te = feats[feats.season == s].copy()
        if len(tr) < 2000 or not len(te):
            continue
        b = fit_models(tr)
        pr = predict_models(b, te)
        te["p_home"] = pr["p_home"]
        te["mu_margin"] = pr["mu_margin"]
        te["mu_total"] = pr["mu_total"]
        te["sigma_m"] = pr["sigma_m"]
        te["sigma_t"] = pr["sigma_t"]
        out.append(te)
        if verbose:
            print(f"  walk-forward: season {s} trained on {len(tr)} games")
    if not out:
        sys.exit("not enough seasons for walk-forward evaluation")
    return pd.concat(out, ignore_index=True)


def fit_blend_weights(preds):
    """Information content of the model beyond the closing line, per market.

    Finds w minimizing log-loss of w*p_model + (1-w)*p_market on walk-forward
    predictions. w=0 means the market already contains everything the model
    knows (betting raw disagreements then just pays vig); w>0 is the fraction
    of the model's opinion that is real signal. Scan uses these to shrink
    edges before any bet is flagged."""
    eps = 1e-9
    out = {}

    def best_w(p, q, y):
        best = (np.inf, 0.0)
        for w in np.arange(0.0, 1.01, 0.05):
            b = np.clip(w * p + (1 - w) * q, eps, 1 - eps)
            ll = -np.mean(y * np.log(b) + (1 - y) * np.log(1 - b))
            if ll < best[0]:
                best = (ll, round(float(w), 2))
        return best[1]

    q = market_prob_home(preds)
    ok = ~np.isnan(q)
    if ok.sum() > 500:
        d = preds[ok]
        out["ml"] = best_w(d.p_home.values, q[ok], d.home_win.values)

    m = preds.sp_home.notna() & preds.sp_home_odds.notna() & preds.sp_away_odds.notna()
    d = preds[m & (preds.margin + preds.sp_home != 0)]
    if len(d) > 500:
        pc = np.array([spread_cover_probs(mm, s, l)
                       for mm, s, l in zip(d.mu_margin, d.sigma_m, d.sp_home)])
        p_cond = pc[:, 0] / (1 - pc[:, 1])
        qq = np.array([devig_proportional(a, b)[0]
                       for a, b in zip(d.sp_home_odds, d.sp_away_odds)])
        out["spread"] = best_w(p_cond, qq, (d.margin + d.sp_home > 0).astype(int).values)

    m = preds.total.notna() & preds.over_odds.notna() & preds.under_odds.notna()
    d = preds[m & (preds.total_pts != preds.total)]
    if len(d) > 500:
        po = np.array([total_over_probs(mm, s, l)
                       for mm, s, l in zip(d.mu_total, d.sigma_t, d.total)])
        p_cond = po[:, 0] / (1 - po[:, 1])
        qq = np.array([devig_proportional(a, b)[0]
                       for a, b in zip(d.over_odds, d.under_odds)])
        out["total"] = best_w(p_cond, qq, (d.total_pts > d.total).astype(int).values)
    return out


def market_prob_home(df):
    """De-vigged home win probability from closing moneylines (NaN where missing)."""
    q = np.full(len(df), np.nan)
    ok = df.ml_home.notna() & df.ml_away.notna()
    for i in np.where(ok)[0]:
        try:
            q[i] = devig_proportional(df.ml_home.iloc[i], df.ml_away.iloc[i])[0]
        except ValueError:
            pass
    return q


def cmd_train(args):
    games = load_games()
    feats = compute_features(games)
    preds = walk_forward(feats, verbose=True)

    eps = 1e-12
    p = np.clip(preds.p_home.values, eps, 1 - eps)
    y = preds.home_win.values
    ll_model = -np.mean(y * np.log(p) + (1 - y) * np.log(1 - p))
    brier = np.mean((p - y) ** 2)
    base = np.clip(np.full_like(p, y.mean()), eps, 1 - eps)
    ll_base = -np.mean(y * np.log(base) + (1 - y) * np.log(1 - base))

    q = market_prob_home(preds)
    ok = ~np.isnan(q)
    qq = np.clip(q[ok], eps, 1 - eps)
    ll_mkt = -np.mean(y[ok] * np.log(qq) + (1 - y[ok]) * np.log(1 - qq))
    ll_model_mkt = -np.mean(y[ok] * np.log(p[ok]) + (1 - y[ok]) * np.log(1 - p[ok]))

    mae_margin = np.mean(np.abs(preds.margin - preds.mu_margin))
    sp_ok = preds.sp_home.notna()
    mae_mkt_margin = np.mean(np.abs(preds.margin[sp_ok] + preds.sp_home[sp_ok]))
    mae_total = np.mean(np.abs(preds.total_pts - preds.mu_total))
    t_ok = preds.total.notna()
    mae_mkt_total = np.mean(np.abs(preds.total_pts[t_ok] - preds.total[t_ok]))

    print(f"\nwalk-forward evaluation ({len(preds)} games, "
          f"seasons {preds.season.min()}-{preds.season.max()}):")
    print(f"  win prob   log-loss {ll_model:.4f}  brier {brier:.4f}  "
          f"(always-home baseline {ll_base:.4f})")
    print(f"  vs market  (same {ok.sum()} games with closing ML): "
          f"model {ll_model_mkt:.4f}  market {ll_mkt:.4f}  "
          f"gap {ll_model_mkt - ll_mkt:+.4f} (positive = market sharper)")
    print(f"  margin MAE model {mae_margin:.2f}  closing spread {mae_mkt_margin:.2f}")
    print(f"  total  MAE model {mae_total:.2f}  closing total  {mae_mkt_total:.2f}")

    print("\ncalibration (predicted home-win prob vs observed):")
    bucket = (np.clip(p, 0, 0.999) * 10).astype(int)
    for bk in sorted(set(bucket)):
        m = bucket == bk
        print(f"  {bk / 10:.1f}-{bk / 10 + .1:.1f}  n={m.sum():5d}  "
              f"pred {p[m].mean():.3f}  observed {y[m].mean():.3f}")

    blend = fit_blend_weights(preds)
    print("\ninformation beyond the closing line (blend weight w; 0 = none, "
          "1 = ignore market):")
    for mk, w in blend.items():
        print(f"  {mk:7s} w = {w:.2f}")
    if all(w == 0 for w in blend.values()):
        print("  -> the market already prices everything this model knows; scan "
              "will flag no bets until the model improves (see README_NBA.md)")

    bundle = fit_models(feats)
    bundle.update({"feats_win": FEATS_WIN, "feats_tot": FEATS_TOT, "blend": blend,
                   "trained_through": str(games.date.max()),
                   "n_games": int(len(feats)),
                   "created": dt.datetime.now(ET).isoformat(timespec="seconds")})
    MODELS.mkdir(exist_ok=True)
    import joblib
    path = MODELS / "nba_edge.joblib"
    joblib.dump(bundle, path)
    print(f"\nsigma(margin)={bundle['sigma_m']:.2f}  sigma(total)={bundle['sigma_t']:.2f}")
    print(f"saved {path} (trained through {bundle['trained_through']})")


# ---------------------------------------------------------------- backtest

def candidate_bets(preds, min_dec, max_dec):
    """All candidate (game, market, side) rows with model edge vs de-vigged close.
    No thresholds applied here; filtering happens later so sweeps are cheap."""
    cands = []
    for r in preds.itertuples():
        # moneyline
        if not (np.isnan(r.ml_home) or np.isnan(r.ml_away)):
            try:
                qh, _ = devig_proportional(r.ml_home, r.ml_away)
                for side, pm, qm, odds in (("ml_home", r.p_home, qh, r.ml_home),
                                           ("ml_away", 1 - r.p_home, 1 - qh, r.ml_away)):
                    dec = american_to_decimal(odds)
                    if min_dec <= dec <= max_dec:
                        cands.append((r.Index, r.date, r.season, "ml", side, odds, dec,
                                      pm, 0.0, qm, pm - qm,
                                      settle(side, dec, r.margin, r.total_pts)))
            except ValueError:
                pass
        # spread
        if not (np.isnan(r.sp_home) or np.isnan(r.sp_home_odds) or np.isnan(r.sp_away_odds)):
            try:
                p_cov, p_push = spread_cover_probs(r.mu_margin, r.sigma_m, r.sp_home)
                qh, qa = devig_proportional(r.sp_home_odds, r.sp_away_odds)
                p_cov_a = 1.0 - p_cov - p_push
                for side, pm, qm, odds in (("sp_home", p_cov, qh, r.sp_home_odds),
                                           ("sp_away", p_cov_a, qa, r.sp_away_odds)):
                    dec = american_to_decimal(odds)
                    cands.append((r.Index, r.date, r.season, "spread", side, odds, dec,
                                  pm, p_push, qm * (1 - p_push), pm - qm * (1 - p_push),
                                  settle(side, dec, r.margin, r.total_pts,
                                         sp_home=r.sp_home)))
            except ValueError:
                pass
        # total
        if not (np.isnan(r.total) or np.isnan(r.over_odds) or np.isnan(r.under_odds)):
            try:
                p_over, p_push = total_over_probs(r.mu_total, r.sigma_t, r.total)
                qo, qu = devig_proportional(r.over_odds, r.under_odds)
                p_under = 1.0 - p_over - p_push
                for side, pm, qm, odds in (("over", p_over, qo, r.over_odds),
                                           ("under", p_under, qu, r.under_odds)):
                    dec = american_to_decimal(odds)
                    cands.append((r.Index, r.date, r.season, "total", side, odds, dec,
                                  pm, p_push, qm * (1 - p_push), pm - qm * (1 - p_push),
                                  settle(side, dec, r.margin, r.total_pts,
                                         line=r.total)))
            except ValueError:
                pass
    return pd.DataFrame(cands, columns=["game", "date", "season", "market", "side",
                                        "odds", "dec", "p_model", "p_push", "q_market",
                                        "edge", "pnl_flat"])


def _bootstrap_roi_ci(pnl, rng, n=4000):
    if len(pnl) < 10:
        return np.nan, np.nan
    pnl = np.asarray(pnl)
    means = [pnl[rng.integers(0, len(pnl), len(pnl))].mean() for _ in range(n)]
    return float(np.percentile(means, 2.5)), float(np.percentile(means, 97.5))


def cmd_backtest(args):
    games = load_games()
    feats = compute_features(games)
    print("computing walk-forward predictions ...")
    preds = walk_forward(feats)
    if not args.include_playoffs:
        preds = preds[preds.playoff == 0]
    if args.seasons:
        lo = int(args.seasons.split("-")[0])
        hi = int(args.seasons.split("-")[1]) if "-" in args.seasons else 9999
        preds = preds[(preds.season >= lo) & (preds.season <= hi)]
    preds = preds.reset_index(drop=True)

    cands = candidate_bets(preds, args.min_dec, args.max_dec)
    thr = {"ml": args.min_edge_ml, "spread": args.min_edge_spread,
           "total": args.min_edge_total}
    markets = args.markets.split(",")
    bets = cands[cands.market.isin(markets)
                 & (cands.edge >= cands.market.map(thr))].copy()
    bets["ev"] = [ev_per_unit(p, d, pp) for p, d, pp
                  in zip(bets.p_model, bets.dec, bets.p_push)]
    bets = bets[bets.ev >= args.min_ev].sort_values(["date", "game"]).reset_index(drop=True)
    if not len(bets):
        sys.exit("no bets pass the filters; lower --min-edge-* or check odds coverage")

    # fractional Kelly bankroll simulation (sequential; same-day bets share the
    # bankroll snapshot of that morning, which mimics placing them together)
    bank = 1.0
    bank_curve, stakes, day_bank, cur_day = [], [], 1.0, None
    for r in bets.itertuples():
        if r.date != cur_day:
            day_bank, cur_day = bank, r.date
        f = min(args.kelly_mult * kelly_fraction(r.p_model / max(1e-9, 1 - r.p_push), r.dec),
                args.kelly_cap)
        stake = f * day_bank
        bank += stake * r.pnl_flat
        stakes.append(stake)
        bank_curve.append(bank)
    bets["stake_kelly"] = stakes
    bets["bank"] = bank_curve

    rng = np.random.default_rng(7)
    print(f"\n=== backtest: {len(bets)} bets over seasons "
          f"{bets.season.min()}-{bets.season.max()} "
          f"({'regular season only' if not args.include_playoffs else 'incl. playoffs'}) ===")
    print(f"filters: edge >= ml {thr['ml']:.1%} / spread {thr['spread']:.1%} / "
          f"total {thr['total']:.1%}, EV >= {args.min_ev:.1%}, "
          f"decimal odds {args.min_dec}-{args.max_dec}, "
          f"{args.kelly_mult:.2f}x Kelly capped at {args.kelly_cap:.1%}\n")

    def summary(df, label):
        if not len(df):
            return
        wins = (df.pnl_flat > 0).sum()
        pushes = (df.pnl_flat == 0).sum()
        roi = df.pnl_flat.mean()
        lo, hi = _bootstrap_roi_ci(df.pnl_flat.values, rng)
        print(f"  {label:<10} n={len(df):5d}  win {wins / max(1, len(df) - pushes):.1%}  "
              f"flat ROI {roi:+.2%}  (95% CI {lo:+.2%} .. {hi:+.2%})  "
              f"avg edge {df.edge.mean():.2%}  avg odds {df.dec.mean():.2f}")

    summary(bets, "ALL")
    for m in markets:
        summary(bets[bets.market == m], m)
    print("\nby season:")
    for s, df in bets.groupby("season"):
        summary(df, str(s))

    print(f"\nKelly bankroll: 1.000 -> {bank:.3f} "
          f"({(bank - 1):+.1%} on starting bankroll; max drawdown "
          f"{(1 - (pd.Series(bank_curve) / pd.Series(bank_curve).cummax()).min()):.1%})")

    # vig baselines on the same games: what blind betting costs
    base = cands[cands.market == "ml"]
    if len(base):
        bh = base[base.side == "ml_home"]
        print(f"\nbaseline (bet every home ML, no model): n={len(bh)} "
              f"ROI {bh.pnl_flat.mean():+.2%}   <- the vig you must out-model")
    sp = bets[bets.market == "spread"]
    if len(sp):
        nw = (sp.pnl_flat > 0).sum()
        npush = (sp.pnl_flat == 0).sum()
        print(f"spread cover rate {nw / max(1, len(sp) - npush):.1%} vs the 52.4% "
              "breakeven at -110 (Cheng/Dade/Lipman/Mills hit the same wall at "
              "50-52.8% with a box-score model)")

    blend = fit_blend_weights(preds)
    print(f"\ncalibrated blend weights (information beyond the close): "
          + ", ".join(f"{k} {v:.2f}" for k, v in blend.items()))
    if all(w == 0 for w in blend.values()):
        print("  -> w=0 across markets: the ROI above is the measured cost of "
              "betting raw model-market disagreement. There is no edge to act "
              "on until the model carries information the close does not.")

    print("\nedge-threshold sweep (flat ROI; pick thresholds from a priori "
          "reasoning, not from this table - it is shown to expose sensitivity):")
    print(f"  {'min_edge':>8} | " + " | ".join(f"{m:>18}" for m in markets))
    for g in [0.01, 0.02, 0.03, 0.04, 0.05, 0.06, 0.08]:
        cells = []
        for m in markets:
            d = cands[(cands.market == m) & (cands.edge >= g)]
            cells.append(f"n={len(d):5d} {d.pnl_flat.mean():+.2%}" if len(d)
                         else f"{'n=0':>12}")
        print(f"  {g:8.0%} | " + " | ".join(f"{c:>18}" for c in cells))

    OUT.mkdir(exist_ok=True)
    bets_out = OUT / "nba_backtest_bets.csv"
    bets.to_csv(bets_out, index=False)

    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    fig, axes = plt.subplots(2, 1, figsize=(11, 7), sharex=True)
    x = np.arange(len(bets))
    axes[0].plot(x, bets.pnl_flat.cumsum(), lw=1.2)
    axes[0].axhline(0, color="k", lw=0.5)
    axes[0].set_ylabel("flat PnL (units)")
    axes[0].set_title(f"NBA edge backtest - {len(bets)} bets, "
                      f"seasons {bets.season.min()}-{bets.season.max()}")
    axes[1].plot(x, bets.bank, lw=1.2, color="darkgreen")
    axes[1].axhline(1, color="k", lw=0.5)
    axes[1].set_ylabel("Kelly bankroll (x start)")
    axes[1].set_xlabel("bet #")
    for s in sorted(bets.season.unique()):
        i0 = int(bets.index[bets.season == s][0])
        axes[0].axvline(i0, color="grey", lw=0.4, ls=":")
        axes[1].axvline(i0, color="grey", lw=0.4, ls=":")
        axes[0].text(i0, axes[0].get_ylim()[1], str(s), fontsize=7, va="top")
    fig.tight_layout()
    chart = OUT / "nba_backtest_equity.png"
    fig.savefig(chart, dpi=120)
    print(f"\nwrote {bets_out}\nwrote {chart}")


# ---------------------------------------------------------------- scan

def cmd_scan(args):
    import joblib
    bundle_path = MODELS / "nba_edge.joblib"
    if not bundle_path.exists():
        sys.exit("no model bundle: run `python nba_edge.py train` first")
    bundle = joblib.load(bundle_path)
    blend = bundle.get("blend", {})
    if blend:
        print("edge shrinkage in effect (blend weights: "
              + ", ".join(f"{k} {v:.2f}" for k, v in blend.items())
              + "); 'edge' below is the calibrated edge, 'edge_raw' the model's "
              "unshrunk disagreement with the market")

    if not args.no_fetch:
        build_dataset(verbose=False)
    games = load_games()
    _, eng = compute_features(games, return_engine=True)

    today = dt.datetime.now(ET).date()
    dates = [today + dt.timedelta(days=i) for i in range(args.days)]
    sess = requests.Session()
    rows = []
    for d in dates:
        js = _get_json(sess, ESPN_SCOREBOARD.format(d=d.strftime("%Y%m%d")))
        for ev in _parse_scoreboard_events(js):
            if ev["status"].startswith("STATUS_SCHEDULED") and ev["season_type"] in (2, 3, 5):
                rows.append(ev)
        time.sleep(0.1)
    seen, upcoming = set(), []
    for ev in rows:
        if ev["event_id"] not in seen:
            seen.add(ev["event_id"])
            upcoming.append(ev)
    if not upcoming:
        print("no upcoming games found on ESPN for the next "
              f"{args.days} day(s)")
        return
    print(f"{len(upcoming)} upcoming games; fetching odds ...")

    recs = []
    for ev in upcoming:
        js = _get_json(sess, ESPN_ODDS.format(eid=ev["event_id"], cid=ev["comp_id"]))
        odds = parse_odds_items((js or {}).get("items"))
        time.sleep(0.1)
        gdate = dt.date.fromisoformat(ev["date"])
        f = eng.pregame(gdate, ev["season"], ev["home"], ev["away"],
                        ev["playoff"], ev["neutral"])
        X = pd.DataFrame([f])
        pr = predict_models(bundle, X)
        p_home = float(pr["p_home"][0])
        mu_m, mu_t = float(pr["mu_margin"][0]), float(pr["mu_total"][0])
        label = f"{ev['away']} @ {ev['home']}"
        base = {"date": ev["date"], "game": label, "p_home": round(p_home, 3),
                "fair_spread": round(-mu_m, 1), "fair_total": round(mu_t, 1),
                "book": (odds or {}).get("provider", "-")}
        if odds is None:
            recs.append({**base, "market": "-", "side": "no odds posted", "odds": "",
                         "p_model": np.nan, "q_market": np.nan, "edge_raw": np.nan,
                         "edge": np.nan, "ev": np.nan, "stake": 0.0})
            continue
        sides = []
        if not (np.isnan(odds["ml_home"]) or np.isnan(odds["ml_away"])):
            qh, qa = devig_proportional(odds["ml_home"], odds["ml_away"])
            sides += [("ml", f"{ev['home']} ML", odds["ml_home"], p_home, 0.0, qh),
                      ("ml", f"{ev['away']} ML", odds["ml_away"], 1 - p_home, 0.0, qa)]
        if not (np.isnan(odds["sp_home"]) or np.isnan(odds["sp_home_odds"])
                or np.isnan(odds["sp_away_odds"])):
            pc, pp = spread_cover_probs(mu_m, bundle["sigma_m"], odds["sp_home"])
            qh, qa = devig_proportional(odds["sp_home_odds"], odds["sp_away_odds"])
            sides += [("spread", f"{ev['home']} {odds['sp_home']:+g}",
                       odds["sp_home_odds"], pc, pp, qh * (1 - pp)),
                      ("spread", f"{ev['away']} {-odds['sp_home']:+g}",
                       odds["sp_away_odds"], 1 - pc - pp, pp, qa * (1 - pp))]
        if not (np.isnan(odds["total"]) or np.isnan(odds["over_odds"])
                or np.isnan(odds["under_odds"])):
            po, pp = total_over_probs(mu_t, bundle["sigma_t"], odds["total"])
            qo, qu = devig_proportional(odds["over_odds"], odds["under_odds"])
            sides += [("total", f"Over {odds['total']:g}", odds["over_odds"],
                       po, pp, qo * (1 - pp)),
                      ("total", f"Under {odds['total']:g}", odds["under_odds"],
                       1 - po - pp, pp, qu * (1 - pp))]
        for market, side, am, pm, pp, qm in sides:
            dec = american_to_decimal(am)
            # shrink the model toward the market by the trained blend weight:
            # only information the close does not already hold counts as edge
            w = blend.get(market, 1.0)
            pb = w * pm + (1 - w) * qm
            ev_u = ev_per_unit(pb, dec, pp)
            f_k = min(args.kelly_mult * kelly_fraction(pb / max(1e-9, 1 - pp), dec),
                      args.kelly_cap)
            recs.append({**base, "market": market, "side": side, "odds": f"{am:+.0f}",
                         "p_model": round(pm, 3), "q_market": round(qm, 3),
                         "edge_raw": round(pm - qm, 4), "edge": round(pb - qm, 4),
                         "ev": round(ev_u, 4),
                         "stake": round(f_k * args.bankroll, 2)})

    df = pd.DataFrame(recs)
    thr = {"ml": args.min_edge_ml, "spread": args.min_edge_spread,
           "total": args.min_edge_total, "-": 9}
    df["play"] = np.where(
        (df.edge >= df.market.map(thr)) & (df.ev >= args.min_ev), "PLAY", "")
    show = df if args.all else df[(df.play == "PLAY") | (df.market == "-")]
    with pd.option_context("display.width", 200, "display.max_rows", 500):
        if len(show):
            print("\n" + show.drop(columns=["p_home"]).to_string(index=False))
        else:
            print("\nno calibrated edges pass the filters today (the normal, "
                  "honest case; rerun with --all to see every market)")
    OUT.mkdir(exist_ok=True)
    out = OUT / f"nba_edges_{today.strftime('%Y%m%d')}.csv"
    df.to_csv(out, index=False)
    print(f"\nwrote {out}")
    print(f"stakes assume bankroll ${args.bankroll:.0f}, {args.kelly_mult:.2f}x Kelly, "
          f"cap {args.kelly_cap:.1%} per bet")


def cmd_openers(args):
    """Scan early lines for totals the model disagrees with, and keep score.

    This is the one measured edge (see RESULTS_NBA.md): the model cannot beat
    closing totals, but when it disagrees with the OPENING total by 3+ points
    the line closes toward the model ~72% of the time (2022-2026, +2.4 pts
    CLV; ~80% and +3.6 pts at 5+). Run this in the morning, as soon after
    lines post as possible - the edge decays as the market corrects."""
    import glob
    import joblib
    bundle_path = MODELS / "nba_edge.joblib"
    if not bundle_path.exists():
        sys.exit("no model bundle: run `python nba_edge.py train` first")
    bundle = joblib.load(bundle_path)
    if not args.no_fetch:
        build_dataset(verbose=False)
    games = load_games()
    _, eng = compute_features(games, return_engine=True)

    # score every earlier openers log whose games now have cached closes
    closes = games.set_index("event_id")[["total", "home_pts", "away_pts"]]
    logs = sorted(glob.glob(str(OUT / "nba_openers_*.csv")))
    hist = pd.concat([pd.read_csv(f, dtype={"event_id": str}) for f in logs],
                     ignore_index=True) if logs else pd.DataFrame()
    if len(hist):
        hist = hist.sort_values("captured")
        # a bet exists from the first capture where the flag condition held,
        # and is graded at that price; CLV uses the earliest capture per game
        flagged = hist[np.abs(hist.mu_total - hist.line) >= args.min_dis] \
            .drop_duplicates("event_id")
        first = hist.drop_duplicates("event_id").join(closes, on="event_id",
                                                      how="inner")
        first = first[first.total.notna()]
        if len(first):
            moved = first[first.line != first.total]
            toward = ((moved.mu_total > moved.line) == (moved.total > moved.line))
            bets = flagged.join(closes, on="event_id", how="inner")
            bets = bets[bets.total.notna()].copy()
            print(f"\n=== live paper record ===")
            print(f"CLV: {toward.mean():.0%} of {len(moved)} moved lines closed "
                  f"toward the model ({len(hist) - len(moved)} unmoved)")
            if len(bets):
                act = bets.home_pts + bets.away_pts
                won = np.where(bets.mu_total > bets.line, act > bets.line,
                               act < bets.line)
                push = act == bets.line
                bets["pnl"] = np.where(push, 0.0, np.where(won, 0.909, -1.0))
                for b in bets.itertuples():
                    res = "PUSH" if b.pnl == 0 else ("WON " if b.pnl > 0 else "LOST")
                    side = "Over" if b.mu_total > b.line else "Under"
                    print(f"  {b.date} {b.game:>10s} {side} {b.line:g} "
                          f"(model {b.mu_total:g}, closed {b.total:g}, "
                          f"final {int(b.home_pts + b.away_pts)}) {res} {b.pnl:+.2f}u")
                print(f"paper bets settled: {len(bets)}  "
                      f"units: {bets.pnl.sum():+.2f}  "
                      f"ROI: {bets.pnl.mean():+.1%} (1u flat per bet)")
            else:
                print("no flagged paper bets settled yet")

    now = dt.datetime.now(ET)
    dates = [now.date() + dt.timedelta(days=i) for i in range(args.days)]
    sess = requests.Session()
    recs, seen = [], set()
    for d in dates:
        js = _get_json(sess, ESPN_SCOREBOARD.format(d=d.strftime("%Y%m%d")))
        for ev in _parse_scoreboard_events(js):
            if not ev["status"].startswith("STATUS_SCHEDULED") \
                    or ev["season_type"] not in (2, 3, 5) \
                    or ev["event_id"] in seen:
                continue
            seen.add(ev["event_id"])
            oj = _get_json(sess, ESPN_ODDS.format(eid=ev["event_id"], cid=ev["comp_id"]))
            odds = parse_odds_items((oj or {}).get("items"))
            time.sleep(0.1)
            if not odds or np.isnan(odds["total"]):
                continue
            f = eng.pregame(dt.date.fromisoformat(ev["date"]), ev["season"],
                            ev["home"], ev["away"], ev["playoff"], ev["neutral"])
            mu_t = float(predict_models(bundle, pd.DataFrame([f]))["mu_total"][0])
            dis = mu_t - odds["total"]
            recs.append({"captured": now.isoformat(timespec="minutes"),
                         "event_id": ev["event_id"], "date": ev["date"],
                         "game": f"{ev['away']} @ {ev['home']}",
                         "book": odds["provider"], "line": odds["total"],
                         "mu_total": round(mu_t, 1), "dis": round(dis, 1),
                         "lean": "OVER" if dis > 0 else "UNDER",
                         "flag": "BET" if abs(dis) >= args.min_dis else ""})
    if not recs:
        print("no scheduled games with posted totals found")
        return
    df = pd.DataFrame(recs).sort_values("dis", key=np.abs, ascending=False)
    with pd.option_context("display.width", 160):
        print("\n" + df.drop(columns=["captured", "event_id"]).to_string(index=False))
    n_bet = (df.flag == "BET").sum()
    print(f"\n{n_bet} flagged at |disagreement| >= {args.min_dis:g} pts "
          f"(historical: ~72% close toward model at 3+, ~80% at 5+; flat stakes, "
          f"this is a bet-the-OPEN strategy - worthless near tip-off)")
    OUT.mkdir(exist_ok=True)
    out = OUT / f"nba_openers_{now.strftime('%Y%m%d_%H%M')}.csv"
    df.to_csv(out, index=False)
    print(f"wrote {out}")


# ---------------------------------------------------------------- selftest

def cmd_selftest(args):
    fails = []

    def check(name, cond):
        print(f"  {'PASS' if cond else 'FAIL'}  {name}")
        if not cond:
            fails.append(name)

    check("american->decimal +150", abs(american_to_decimal(150) - 2.5) < 1e-12)
    check("american->decimal -200", abs(american_to_decimal(-200) - 1.5) < 1e-12)
    check("parse EVEN", parse_american("EVEN") == 100.0)
    check("parse +120 string", parse_american("+120") == 120.0)
    check("parse PK line", parse_line("PK") == 0.0)

    qh, qa = devig_proportional(-110, -110)
    check("devig -110/-110 symmetric", abs(qh - 0.5) < 1e-12 and abs(qh + qa - 1) < 1e-12)
    qh, qa = devig_proportional(-200, 170)
    check("devig sums to 1", abs(qh + qa - 1) < 1e-12 and qh > 0.6)
    ph, pa = devig_power(-200, 170)
    check("power devig sums to 1", abs(ph + pa - 1) < 1e-6)

    check("kelly p=.55 evens = 10%", abs(kelly_fraction(0.55, 2.0) - 0.10) < 1e-12)
    check("kelly clips negative", kelly_fraction(0.40, 2.0) == 0.0)
    check("EV zero at fair odds", abs(ev_per_unit(0.5, 2.0)) < 1e-12)

    pw, pp = spread_cover_probs(0.0, 12.0, 0.0)  # pick'em, integer line
    check("pickem cover symmetric", abs(pw - (1 - pw - pp) ) < 1e-9 and pp > 0)
    pw1, _ = spread_cover_probs(5.0, 12.0, -3.5)
    pw2, pp2 = spread_cover_probs(5.0, 12.0, -13.5)
    check("cover prob falls as line grows", pw1 > pw2 and pp2 == 0.0)
    po, _ = total_over_probs(220.0, 18.0, 210.5)
    check("over prob > .5 when mu above line", po > 0.5)

    check("settle spread push refunds", settle("sp_home", 1.91, -3, 200, sp_home=3) == 0.0)
    check("settle ml away win", settle("ml_away", 2.5, -5, 200) == 1.5)
    check("settle under loss", settle("under", 1.91, 2, 230, line=220.0) == -1.0)

    eng = FeatureEngine()
    f1 = eng.pregame(dt.date(2020, 1, 1), 2019, "BOS", "NYK", False, False)
    check("initial elo diff = home adv",
          abs(f1["elo_diff"] - eng.hca_ma * ELO_PER_POINT) < 1e-9)
    eng.update(dt.date(2020, 1, 1), 2019, "BOS", "NYK", 110, 100, False)
    total_elo = eng.elo["BOS"] + eng.elo["NYK"]
    check("elo zero-sum", abs(total_elo - 3000.0) < 1e-9)
    check("winner gains elo", eng.elo["BOS"] > 1500.0)
    f2 = eng.pregame(dt.date(2020, 1, 2), 2019, "BOS", "NYK", False, False)
    check("b2b flag set", f2["b2b_h"] == 1.0 and f2["rest_h"] == 1.0)
    # 110-100 home win vs 100-expected: home offense and the share the away
    # defense concedes both rise; the away offense scored exactly par
    check("O/D strengths update", eng.off["BOS"] > 1.0 and eng.dfn["NYK"] > 1.0
          and abs(eng.off["NYK"] - 1.0) < 1e-9 and f2["od_margin"] > 0)

    # no-leak: pregame features for game 2 must not depend on game 2's result
    eng_a, eng_b = FeatureEngine(), FeatureEngine()
    for e in (eng_a, eng_b):
        e.pregame(dt.date(2020, 1, 1), 2019, "BOS", "NYK", False, False)
        e.update(dt.date(2020, 1, 1), 2019, "BOS", "NYK", 101, 99, False)
    fa = eng_a.pregame(dt.date(2020, 1, 3), 2019, "BOS", "NYK", False, False)
    fb = eng_b.pregame(dt.date(2020, 1, 3), 2019, "BOS", "NYK", False, False)
    eng_a.update(dt.date(2020, 1, 3), 2019, "BOS", "NYK", 120, 80, False)
    eng_b.update(dt.date(2020, 1, 3), 2019, "BOS", "NYK", 80, 120, False)
    check("no feature leakage", fa == fb)
    f_next_a = eng_a.pregame(dt.date(2020, 1, 5), 2019, "BOS", "NYK", False, False)
    f_next_b = eng_b.pregame(dt.date(2020, 1, 5), 2019, "BOS", "NYK", False, False)
    check("results do flow into later games", f_next_a != f_next_b)

    # season rollover regresses toward the mean
    eng2 = FeatureEngine()
    eng2.elo["BOS"] = 1700.0
    eng2.team_season["BOS"] = 2019
    eng2._roll("BOS", 2020)
    check("season carryover regresses", 1500 < eng2.elo["BOS"] < 1700)

    # tiny end-to-end: models fit and predict on synthetic data
    rng = np.random.default_rng(0)
    n = 400
    synth = pd.DataFrame({
        "elo_diff": rng.normal(0, 100, n), "elo_sum": rng.normal(3000, 50, n),
        "rest_h": rng.integers(1, 5, n).astype(float),
        "rest_a": rng.integers(1, 5, n).astype(float),
        "b2b_h": 0.0, "b2b_a": 0.0, "form_diff": rng.normal(0, 3, n),
        "pace_h": rng.normal(220, 5, n), "pace_a": rng.normal(220, 5, n),
        "od_margin": rng.normal(0, 4, n), "od_total": rng.normal(220, 8, n),
        "league_ma": 220.0, "playoff": 0.0, "hca": 2.8,
    })
    synth["margin"] = synth.elo_diff / 28 + rng.normal(0, 12, n)
    synth["total_pts"] = (synth.pace_h + synth.pace_a) / 2 + rng.normal(0, 18, n)
    synth["home_win"] = (synth.margin > 0).astype(int)
    try:
        b = fit_models(synth)
        pr = predict_models(b, synth.head(5))
        check("models fit & predict", len(pr["p_home"]) == 5
              and 0 < pr["p_home"][0] < 1 and b["sigma_m"] > 5)
    except Exception as exc:  # noqa: BLE001
        check(f"models fit & predict ({exc})", False)

    print(f"\n{'ALL CHECKS PASSED' if not fails else f'{len(fails)} FAILURES: {fails}'}")
    sys.exit(1 if fails else 0)


# ---------------------------------------------------------------- CLI

def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)

    sub.add_parser("selftest", help="validate math + feature engine, no network")
    f = sub.add_parser("fetch", help="build games+odds dataset")
    f.add_argument("--force-archive", action="store_true",
                   help="re-download the historical archive")
    f.add_argument("--box", action="store_true",
                   help="also backfill per-game player box scores (ESPN era)")
    f.add_argument("--open", action="store_true",
                   help="also backfill opening lines (ESPN era)")
    f.add_argument("--teamstats", action="store_true",
                   help="also backfill team box statistics (ESPN era)")

    sub.add_parser("train", help="walk-forward eval + save model bundle")

    def betting_args(p):
        p.add_argument("--min-edge-ml", type=float, default=0.03)
        p.add_argument("--min-edge-spread", type=float, default=0.03)
        p.add_argument("--min-edge-total", type=float, default=0.03)
        p.add_argument("--min-ev", type=float, default=0.01)
        p.add_argument("--kelly-mult", type=float, default=0.25)
        p.add_argument("--kelly-cap", type=float, default=0.015,
                       help="max fraction of bankroll on one bet")

    b = sub.add_parser("backtest", help="simulate policy vs historical closing lines")
    betting_args(b)
    b.add_argument("--markets", default="ml,spread,total")
    b.add_argument("--min-dec", type=float, default=1.30,
                   help="skip prices shorter than this (heavy favorites)")
    b.add_argument("--max-dec", type=float, default=4.50,
                   help="skip prices longer than this (longshots)")
    b.add_argument("--include-playoffs", action="store_true")
    b.add_argument("--seasons", default="",
                   help="restrict test window, e.g. 2018 or 2018-2023")

    o = sub.add_parser("openers", help="morning scan: totals vs freshly posted "
                                       "lines (the one measured edge)")
    o.add_argument("--min-dis", type=float, default=4.0,
                   help="flag games where |model - line| >= this many points")
    o.add_argument("--days", type=int, default=2)
    o.add_argument("--no-fetch", action="store_true")

    s = sub.add_parser("scan", help="today's edges from live ESPN odds")
    betting_args(s)
    s.add_argument("--days", type=int, default=2, help="days ahead to scan")
    s.add_argument("--bankroll", type=float, default=1000.0)
    s.add_argument("--all", action="store_true", help="show PASS rows too")
    s.add_argument("--no-fetch", action="store_true",
                   help="skip refreshing recent results first")

    args = ap.parse_args()
    if args.cmd == "selftest":
        cmd_selftest(args)
    elif args.cmd == "fetch":
        if args.force_archive and (DATA / "sbr_archive.json").exists():
            (DATA / "sbr_archive.json").unlink()
        build_dataset()
        if args.box:
            eg = pd.read_csv(DATA / "espn_games.csv",
                             dtype={"event_id": str, "comp_id": str})
            fetch_espn_box(eg)
        if args.open:
            eg = pd.read_csv(DATA / "espn_games.csv",
                             dtype={"event_id": str, "comp_id": str})
            fetch_espn_open(eg)
        if args.teamstats:
            eg = pd.read_csv(DATA / "espn_games.csv",
                             dtype={"event_id": str, "comp_id": str})
            fetch_espn_teamstats(eg)
    elif args.cmd == "train":
        cmd_train(args)
    elif args.cmd == "backtest":
        cmd_backtest(args)
    elif args.cmd == "openers":
        cmd_openers(args)
    elif args.cmd == "scan":
        cmd_scan(args)


if __name__ == "__main__":
    main()
