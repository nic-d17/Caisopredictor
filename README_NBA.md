# NBA betting edge finder

Models NBA game outcomes, compares them to sportsbook odds, and surfaces bets where the
model's probability beats the de-vigged market probability — sized with fractional Kelly
so that, across a high volume of small edges, the reward/risk profile is favorable.
Covers three markets per game: moneyline, point spread, and game total.

**The shipped verdict** (see [RESULTS_NBA.md](RESULTS_NBA.md)): over 15,600 out-of-sample
games this model carries **zero information beyond the closing line** (optimal
model/market blend weight w = 0.00 in all three markets), and betting its raw
disagreements would have lost 5% per bet — worse than betting blind. The pipeline
measures this honestly and the close-line scanner therefore flags nothing.

**The one validated edge is against the *opening* total**: when the model disagrees with
a freshly posted total by 3+ points, the line closes toward the model 72% of the time in
2022–2026 (+2.4 pts of closing line value per bet; ~80% and +11% ROI at 5+ points —
full tables and caveats in RESULTS_NBA.md). `python nba_edge.py openers`, run each
morning as lines post, flags those games, logs every quote, and keeps the live CLV
score. That perishable open-line window — not the closing line — is where this
prediction system has measurable value.

## Read this first: what an "edge" really is

A sportsbook price is not a fair price. A -110/-110 spread implies 52.4% + 52.4% = 104.8%
of probability; the extra 4.8% is the vig. **De-vigging** removes it, giving the market's
fair probability. Your edge is `p_model − p_market_fair`, and it is only real if your
model is better calibrated than the market on that game.

Two facts to keep front of mind:

1. **Closing lines are brutally efficient.** NBA closers are among the sharpest prices in
   all of sports betting. The backtest here bets against *closing* lines, which is the
   hardest possible test — in live betting you can often do better than close (betting
   early, shopping multiple books), but you can also do worse.
2. **Volume does not create edge, it reveals it.** High volume with a real edge compounds;
   high volume with no edge just pays the vig faster. That is why the backtest reports a
   bootstrap confidence interval on ROI and a blind-bet baseline — if the CI straddles the
   baseline, the "edge" is noise.

The honest use of this tool: run the backtest, look at the confidence intervals, and only
scale real money into a strategy whose lower bound clears zero. Treat everything else as
paper-trading infrastructure for measuring whether your edge exists.

## Quickstart

```bash
pip install -r requirements.txt

python nba_edge.py selftest     # validates the math + feature engine, no network
python nba_edge.py fetch        # ~35 min first run (cached, incremental afterwards)
python nba_edge.py train        # walk-forward eval + saves models/nba_edge.joblib
python nba_edge.py backtest     # simulate the policy vs real closing lines
python nba_edge.py scan         # today's edges vs current lines (close-calibrated)
python nba_edge.py openers      # MORNING scan vs freshly posted totals - the edge
```

Daily use is just `python nba_edge.py scan --bankroll 2000` — it refreshes recent
results incrementally, pulls live lines, and prints anything passing the edge filters
(most days: nothing; that is the filter doing its job).

## Data (free, no keys)

- **2011-12 → 2021-22**: sportsbookreview historical archive (public GitHub mirror of
  `sportsbookreviewsonline.com` data): final scores plus closing moneylines, spreads and
  totals for ~13.9k games. The archive carries no spread/total prices, so the standard
  -110 is assumed on those markets.
- **2022-23 → present**: ESPN public APIs — `site.api.espn.com` scoreboard for scores and
  schedule, `sports.core.api.espn.com` for per-game odds, including the stored *closing*
  line on finished games (ESPN BET, falling back to DraftKings/Caesars/consensus).
  The same endpoint serves the live lines that `scan` uses.

Everything is cached under `data/nba/` and refreshes only pull the gap, mirroring the
CAISO fetcher. Preseason, All-Star and exhibition games are excluded; play-in games are
tagged as playoffs.

## Model

Deliberately boring, because boring survives walk-forward:

- **Ratings**: Elo with margin-of-victory multiplier (FiveThirtyEight-style), adaptive
  home-court advantage, and 75% season-to-season carryover — plus time-varying
  offensive/defensive strengths, opponent-normalized with a forgetting factor (after
  Cheng, Dade, Lipman & Mills, *Predicting the Betting Line in NBA Games*), which feed
  expected-score features for the margin and especially the totals models. Everything is
  updated chronologically over all ~19k games so there is no lookahead.
- **Features**: Elo difference (incl. home court), rest days each side, back-to-back
  flags, last-10 scoring-margin form, rolling pace (for totals), league scoring
  environment (EWMA of totals — catches the 2011→2025 pace/offense drift), playoff flag.
- **Win probability**: logistic regression on those features (calibration reported by
  bucket in `train`).
- **Spread / total probabilities**: ridge regressions predict margin and total; residual
  sigma (≈12 and ≈18 points) turns any line into a cover/over probability via a normal
  CDF with correct push handling on integer lines.
- **Evaluation is walk-forward by season**: models predicting season S are trained only
  on seasons before S. `train` prints log-loss/Brier vs two yardsticks: an always-home
  baseline and — the one that matters — the de-vigged closing moneyline itself.

The feature engine is a single code path (`FeatureEngine`) used identically in training
and live scanning, so there is no train/serve skew.

## Betting policy

For every game and market, both sides are priced:

- model probability `p` (with push probability on integer lines),
- market fair probability `q` after proportional de-vig,
- raw edge `p − q`, and — the number that gates bets — the **calibrated edge**.

Raw model-market disagreement is not edge: a model that is wrong more often than the
market shows *huge* raw edges exactly when it is most wrong. So `train` fits, per market,
the blend weight `w` that maximizes out-of-sample likelihood of `w·p + (1−w)·q`, and
`scan` shrinks every probability by it before computing edge, EV and stakes. `w` is the
measured fraction of the model's opinion that is real signal; with the current feature
set it is 0.00 (see RESULTS_NBA.md), so nothing gets flagged — by design.

When calibrated edge clears the threshold (default 3%), EV ≥ 1%, and the price is inside
1.30–4.50 decimal (no heavy favorites, no longshots — both ends are where model error and
market bias hurt most), stakes are **0.25× Kelly, capped at 1.5% of bankroll per bet**.
Full Kelly is a volatility machine; a quarter of it gives up ~25% of growth for ~4× less
variance, which is what makes high volume survivable.

## Backtest

`backtest` replays the policy over every walk-forward season (2014-15 onward; regular
season by default) against the real closing lines, and reports per market and per season:
bet count, win rate, flat-stake ROI with a bootstrap 95% CI, the Kelly bankroll path with
max drawdown, a blind-bet-every-home-ML baseline (the vig you must out-model), and an
edge-threshold sweep so you can see how sensitive results are to the filter — pick
thresholds from reasoning, not from the sweep, or you are overfitting the backtest.

Outputs: `forecasts/nba_backtest_bets.csv` (every simulated bet) and
`forecasts/nba_backtest_equity.png` (flat PnL and Kelly bankroll curves).

Results from the shipped run are in [RESULTS_NBA.md](RESULTS_NBA.md).

## Live scanning

```bash
python nba_edge.py scan --days 2 --bankroll 1000 --all
```

For each upcoming game: model win probability, fair spread/total, the book's current
line, both-side edges, EV, and the capped quarter-Kelly stake. Rows passing the filters
are marked `PLAY`; `--all` shows every market. Saved to `forecasts/nba_edges_<date>.csv`.

## Known gaps and next steps

1. **Injuries/lineups: built, measured, absorbed.** `fetch --box` caches per-player box
   scores (ESPN era), `BoxEngine` turns them into missing-production and eFG% features,
   and `fetch_injuries` reads the live report. Three feature constructions all left the
   walk-forward log-loss and blend weights unchanged (see RESULTS_NBA.md): Elo absorbs
   absences within games, the market within minutes. Only a *faster-than-the-line* feed
   would change this.
2. **One book's line is not the market.** `scan` prices ESPN BET (fallbacks aside). Real
   +EV practice is line shopping: the best of 5+ books is worth roughly 1-2% EV on its
   own, often more than a team-level model finds. The odds parser is provider-agnostic,
   so adding The Odds API (free tier, `ODDS_API_KEY`) for multi-book scanning is next.
3. **Archive spread/total prices are assumed -110**, the overwhelming convention, but
   actual closers vary ±5 cents; ML backtest numbers are exact, spread/total ROI is
   approximate at the cent level.
4. **CLV tracking.** The scan CSVs record the price you saw; joining them later against
   the close (same odds endpoint) measures closing-line value — the fastest statistically
   significant read on whether your bets have edge, long before PnL converges.
5. Player props and alternate lines are softer markets than mainlines, but need
   player-level data this pipeline doesn't carry yet.
6. **Per-game box scores (shooting splits).** Cheng et al. found effective FG% the stat
   most correlated with scoring; their eFG%-based score regressions are the natural
   upgrade to the O/D strength features once the fetch layer pulls team box scores.

## Reality check (please read)

- The backtest CIs are wide: thousands of bets are needed before skill separates
  from variance. Expect losing months inside winning years even with a real edge.
- Never bet more than the Kelly cap suggests, never chase drawdowns, and size the
  bankroll to money you can lose entirely.
- Sportsbooks limit or ban consistently winning accounts; volume accelerates that too.
- Sports betting legality varies by jurisdiction — this is analysis tooling, not
  betting advice.

## Files

- `nba_edge.py` — everything: fetch, features, train, backtest, scan, selftest
- `data/nba/` — cached games + odds (created on first fetch)
- `models/nba_edge.joblib` — trained model bundle
- `forecasts/nba_backtest_*.{csv,png}`, `forecasts/nba_edges_*.csv` — outputs
