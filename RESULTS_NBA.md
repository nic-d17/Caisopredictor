# NBA edge finder — shipped results (2026-11-11)

Everything below is out-of-sample: models predicting season S were trained only on
seasons strictly before S, and the betting simulation uses real closing lines.

## Dataset

19,334 games, 2011-12 through 2026-27 (up to 2026-11-10), with closing moneyline on
~100% and closing spread/total on 91-100% per season. Sources: sportsbookreview archive
(2011-2022) and ESPN's stored closing lines (2022-present). Two archive defects were
found and fixed: 11 corrupt Finals rows, and the entire 2019-20 bubble restart mis-dated
one year early (which had been silently corrupting Elo chronology and rest-day features —
fixing it alone improved that season's log-loss from 0.69 to 0.63).

## Headline finding

**This model has no edge against NBA closing lines. The market already contains
everything it knows.**

The cleanest measurement: blend the model's probability with the de-vigged closing
probability, `w·p_model + (1−w)·p_market`, and find the `w` that maximizes out-of-sample
likelihood over 15,600+ walk-forward games:

| market | optimal w | meaning |
|---|---|---|
| moneyline | **0.00** | 100% of the model's useful content is already in the price |
| spread | **0.00** | same |
| total | **0.00** | same |

This is not a failed project — it is the correct, expected result for a team-level model
built from public box-score-era data, and the pipeline now measures it honestly. The
`scan` command shrinks every edge by these weights before flagging a bet, so with w=0 it
flags nothing. When a future feature (injuries, lineups, multi-book prices) pushes w
above zero, PLAY flags appear by themselves — that is the signal the model finally knows
something the close does not.

## Forecast quality (walk-forward, 15,631 games, seasons 2014-2026)

| metric | model | closing line | always-home |
|---|---|---|---|
| win-prob log-loss | 0.6167 | **0.5944** | 0.6842 |
| win-prob Brier | 0.2142 | — | — |
| margin MAE (pts) | 10.48 | **10.07** | — |
| total MAE (pts) | 14.75 | **14.16** | — |

The model is well-calibrated (bucket-level predicted vs observed within ~2% everywhere,
overall home bias +1.1%) and far better than naive baselines — it is simply not better
than the market. The gap (0.022 log-loss) is about what the literature attributes to
injury/lineup news, which the market has at close and this model does not.

## Cost of betting raw disagreement (the backtest)

Policy: bet any side where raw model edge ≥ 3% after proportional de-vig, EV ≥ 1%,
price 1.30-4.50 decimal; regular season 2014-15 → 2026-27; real closing lines
(archive spread/total priced at the standard −110).

| market | bets | win rate | flat ROI | 95% CI |
|---|---|---|---|---|
| all | 28,874 | 48.1% | **−5.02%** | −6.15% .. −3.83% |
| moneyline | 7,815 | 43.7% | −4.95% | −7.53% .. −2.38% |
| spread | 10,298 | 49.8% | −4.87% | −6.75% .. −3.08% |
| total | 10,761 | 49.7% | −5.21% | −7.09% .. −3.37% |

Blind-bet-every-home-moneyline baseline on the same games: **−3.94%** (the raw vig).
Betting the model's disagreements did *worse* than betting blind, and the threshold sweep
shows it monotonically worsening at higher "edge" cutoffs on spread/total (−6% to −7% at
8%+): adverse selection in its purest form — **the more this model disagrees with the
closing line, the more likely the line is right.** Every season of thirteen came out
negative. A quarter-Kelly bankroll compounding those bets goes to ~zero; the equity
curves are in `forecasts/nba_backtest_equity.png`, every simulated bet in
`forecasts/nba_backtest_bets.csv`.

## What this buys you

1. **A working measurement instrument.** Fetch → features → walk-forward → de-vig →
   CI'd backtest, with no lookahead (verified by a leakage selftest) and a single
   feature code path for training and live scanning. Any model change gets a trustworthy
   verdict in minutes: `train` prints the blend weight, `backtest` prints what acting on
   it would have cost.
2. **A live scanner wired to real prices** that refuses to recommend bets its own
   history says are worthless — and will start recommending them the moment the model
   earns a nonzero weight.
3. **A calibrated probability model** (log-loss 0.617 vs 0.684 naive) useful for
   anything that doesn't require beating the close: schedule simulation, fair-line
   sanity checks, spotting a book whose line is far off the model *and* the consensus.

## Where a real edge would have to come from

In rough order of expected value per unit of effort:

1. **Line shopping across books** — mechanical, model-free EV of ~1-2% on the best price
   of 5+ books; the parser is provider-agnostic and The Odds API slots in directly.
2. **Injury/lineup/rest news faster than the line moves** — the single factor the 0.022
   log-loss gap points at; needs an availability feed with timestamps.
3. **Early/opening lines and derivatives** — this backtest proves nothing about softer
   prices: openers, player props, alternate lines, live betting. Those are where
   team-level models historically still find positive CLV.
4. **CLV tracking as the success metric** — join `scan` CSVs against the close a day
   later; beating the close consistently is statistically visible within weeks, PnL only
   after thousands of bets.

Until one of those moves w above zero, the only +EV action this tool endorses is not
betting.
