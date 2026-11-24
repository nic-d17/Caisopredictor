# NBA Line Predictor

A complete, honestly-measured NBA betting research system: it models game outcomes,
compares them to real sportsbook prices, backtests every idea walk-forward against
real closing lines, and only flags a bet where the measurements say an edge exists.

Built in a week of daily iteration. Every claim below is reproducible from the code
and cached data in this repo; the full numbers live in [RESULTS_NBA.md](RESULTS_NBA.md).

## The two headline results

**1. Against closing lines, no public-data model has an edge — and this one proves it
about itself.** Over 15,600+ out-of-sample games, the optimal blend of model and
market probabilities puts **zero weight on the model** in all three markets
(moneyline, spread, total). Betting its raw disagreements with the close would have
lost ~5% per bet — worse than betting blind. Eleven separate feature experiments
(tuning, recency, injuries/availability, eFG%, travel, player-level composition,
schedule strength, venue splits, 3-pt reliance...) all failed to change this. The
scanner therefore stakes $0 against closing lines, by design, and has been right
every single day it ran live.

**2. Against *opening* totals, the model has a real, validated edge.** When it
disagrees with a freshly posted total by 3+ points, the line subsequently closes
*toward the model* — 72% of the time over 2022–2026 (1,672 line moves, +2.4 pts of
closing-line value per bet), rising to **80% toward-model and +11% ± 6% ROI at 5+
points of disagreement**. The effect replicates independently on 2014–2021 archive
data and in every individual season. The model cannot beat where the line finishes;
it demonstrably knows where the line is going. The edge lives in the window after
lines post and decays as the market corrects — a bet-the-open strategy, worthless at
tip-off.

## Quickstart

```bash
pip install -r requirements.txt

python nba_edge.py selftest     # validates math + feature engine, no network
python nba_edge.py fetch        # incremental; full rebuild ~35 min, cached here already
python nba_edge.py train        # walk-forward eval + saves the model bundle
python nba_edge.py backtest     # replay the betting policy vs real closing lines
python nba_edge.py openers      # MORNING: totals vs freshly posted lines - the edge
python nba_edge.py scan         # any time: close-calibrated scan (will stake $0)
```

All data ships in `data/nba/` (19,400+ games with closing lines 2011→present, opening
lines, 145k player box rows, team Four-Factors stats), so everything runs immediately;
`fetch` just tops up new games.

## The daily workflow

1. **Morning, as soon as lines post:** `python nba_edge.py openers`. It prints every
   scheduled game's posted total vs the model's number, flags 4+ point disagreements
   as `BET` (flat stakes), logs every quote with a timestamp, and — most importantly —
   **auto-scores its own past flags** against the closes as they land, so the live CLV
   record accumulates where you can see it. Trust the record over the backtest; give
   it 30–50 flagged games before sizing up.
2. **Weekly:** `python nba_edge.py train` to fold the latest games into the bundle
   (ratings update on every fetch regardless; coefficients drift slowly).
3. **Whenever curious:** `backtest` re-runs the full closing-line simulation;
   `scan --all` shows the close-calibrated view of today's board.

## How it works

- **Data** (free, no keys): sportsbookreview archive (2011-12→2021-22 closing and
  opening lines) + ESPN public APIs (scores, closing/opening lines, player and team
  box scores, live injury list, 2022-23→present, and live odds for scanning).
  Everything cached and incremental. Known archive defects (corrupt rows, the
  mis-dated 2020 bubble restart) are repaired in the loader.
- **Ratings:** margin-adjusted Elo with season carryover and *adaptive* home-court
  advantage (tracks its real decline from ~3 to ~2 points), plus time-varying
  opponent-normalized offensive/defensive strengths with a forgetting factor (after
  Cheng, Dade, Lipman & Mills, *Predicting the Betting Line in NBA Games* — the one
  literature idea that measurably helped, on totals).
- **Features:** Elo diff, O/D expected points, rest days, back-to-backs, last-10 form,
  rolling pace, league scoring environment, playoff flag — all computed by one
  chronological engine used identically in training and live scanning (no
  train/serve skew, no lookahead; verified by a leakage selftest).
- **Models:** calibrated logistic regression for win probability; ridge regressions
  for margin and total with residual sigmas turning any line into a cover/over
  probability (push-aware on integer lines).
- **Edge math:** proportional (and power) de-vig, EV per unit, fractional Kelly with a
  hard cap — and **edge shrinkage**: `train` fits the per-market weight `w` that
  maximizes out-of-sample likelihood of `w·model + (1−w)·market`; the close-line
  scanner only acts on the shrunken edge. With w = 0 it correctly refuses to bet.

## The experimental ledger

Every idea was tested walk-forward (models predicting season S trained only on
earlier seasons) and judged against the market. The record:

| experiment | verdict |
|---|---|
| Elo + rest/form baseline vs close | market sharper by 0.022 log-loss |
| HGB vs logistic | tie |
| bubble-season data repair | real (0.69 → 0.63 LL that season) |
| adaptive home-court advantage | real (halved home bias) |
| O/D strengths (Cheng et al.) | real on totals (MAE 14.75 → 14.54) |
| hyperparameter sweep (K, λ, recency) | flat optimum, nothing |
| availability / missing production (3 variants) | signal exists, already priced |
| eFG% team features | nothing |
| travel / time zones / 3-in-4 / altitude | nothing |
| player-level bottom-up composition | correlates, adds nothing |
| schedule strength, venue splits, 3-pt reliance | nothing |
| **model vs opening totals** | **72–80% toward-model, +2.4–3.6 pts CLV — validated** |
| Four Factors + true pace (possessions) | nothing — tMAE and openers metrics unchanged |

Fourteen experiments, one surviving edge — and with the Four Factors null, every
canonical team-level basketball statistic has now been tested. The model sits at the
information ceiling of its data class; further gains require different *data*
(multi-book prices, player props), not more indicators. That ratio is what honest
quant work on a mature market looks like.

## Reality check (please read)

- The openers edge assumes −110 pricing, one book's recorded open, and lower limits
  than closing bets; the live CLV log is the ongoing proof, not the backtest.
- Never bet more than small flat stakes until the live record is significant. Variance
  dominates for hundreds of bets; losing streaks inside a winning strategy are normal.
- Books limit winners, and they limit opener-hunters fastest of all.
- Size the bankroll to money you can lose entirely. Betting legality varies by
  jurisdiction. This is analysis tooling, not betting advice.

## Files

- `nba_edge.py` — everything: fetch, features, train, backtest, scan, openers, selftest
- `data/nba/` — games + closing/opening lines, player and team box scores (cached)
- `models/nba_edge.joblib` — trained bundle
- `forecasts/` — backtest outputs, daily scan logs, openers CLV log
- `RESULTS_NBA.md` — the full measured record with tables and caveats

## Roadmap

1. Run `openers` daily and let the live CLV record accumulate — the strategy is built;
   what it needs now is track record, not features.
2. Multi-book line shopping via The Odds API (free key) — ~1–2% mechanical EV and the
   natural companion to a bet-the-open strategy.
3. Player props — the softest mainstream market; the player box-score layer here is
   the data foundation it needs.
