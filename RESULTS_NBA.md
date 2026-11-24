# NBA edge finder — shipped results (2026-11-11, rev. with O/D strengths)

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
| win-prob log-loss | 0.6168 | **0.5944** | 0.6842 |
| win-prob Brier | 0.2142 | — | — |
| margin MAE (pts) | 10.48 | **10.07** | — |
| total MAE (pts) | 14.54 | **14.16** | — |

The totals number includes the one feature upgrade adopted from Cheng, Dade, Lipman &
Mills (below): time-varying opponent-normalized offensive/defensive strengths with a
forgetting factor. It cut total MAE from 14.75 to 14.54 — about a third of the gap to
the closing total — while leaving win-prob and margin accuracy unchanged (Elo already
carries that signal) and the blend weights at zero.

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
| all | 27,876 | 47.9% | **−5.26%** | −6.39% .. −4.05% |
| moneyline | 7,785 | 43.9% | −4.63% | −7.22% .. −1.99% |
| spread | 10,283 | 49.6% | −5.23% | −7.03% .. −3.43% |
| total | 9,808 | 49.4% | −5.80% | −7.63% .. −3.91% |

Blind-bet-every-home-moneyline baseline on the same games: **−3.94%** (the raw vig).
Betting the model's disagreements did *worse* than betting blind, and the threshold sweep
worsens toward higher "edge" cutoffs on spread/total (−6.5% to −6.8% at 8%+): adverse
selection in its purest form — **the more this model disagrees with the closing line,
the more likely the line is right.** The spread cover rate is 49.6% against the 52.38%
breakeven that −110 pricing demands. Every season of thirteen came out negative. A
quarter-Kelly bankroll compounding those bets goes to ~zero; the equity curves are in
`forecasts/nba_backtest_equity.png`, every simulated bet in
`forecasts/nba_backtest_bets.csv`.

## Related work: the same wall, measured independently

Cheng, Dade, Lipman & Mills, *Predicting the Betting Line in NBA Games* (Stanford),
attack the identical problem from box scores: 10 years of scraped per-game team stats,
lasso-reduced features, bagged SVM/Naive Bayes classifiers, and — their centerpiece — a
time-varying offensive/defensive strength model with a forgetting factor, normalized by
opponent strength, predicting each team's score to derive a spread. Their findings match
this pipeline's one for one:

- ~68-69% win prediction accuracy (vs ESPN Accuscore's 70.3%); our calibrated
  probabilities imply the same range.
- Against the spread: **50-52.8% across validation schemes, below the 52.4% breakeven**
  — "we are certainly not beating the requisite 52.4% prediction accuracy required to
  enact a financially rewarding betting strategy." Ours: 49.6%.
- Their scatter of lines vs outcomes shows the books "do a good job splitting their
  predictions in half" — the graphical version of our w = 0 blend weight.
- Their conclusion — the quality and complexity of the data, not the learner, is what
  decides success — is the roadmap section below in different words.

We adopted their O/D-strength idea directly (`od_margin`/`od_total` features,
`OD_LAMBDA` forgetting factor in `nba_edge.py`), which produced the totals improvement
above. Their eFG%-based scoring regressions are the natural next step once per-game box
scores (shooting splits) are added to the fetch layer.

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

## The availability experiment (2026-11-23): a measured negative

The leading hypothesis for the 0.02 log-loss gap was player availability. We built it:
per-player box scores for all 5,530 ESPN-era games (145k player rows), EWMA production
values, rotation detection, and a live injury-report hook — then A/B'd three feature
constructions on 2023-2026 walk-forward windows:

| variant | LL vs base 0.6055 | blend w |
|---|---|---|
| per-team missing production + eFG% for/against (6 features) | 0.6073 (worse) | 0.00 |
| missing-production differential + sum (2 features) | 0.6053 (noise) | 0.00 |
| fresh absences only (played last game, out tonight) | 0.6055 (nil) | 0.00 |

The underlying signal is real — when one side is missing 15+ points of rotation
production, the healthier side wins 62.3% (697 games) — but the model already knows:
Elo and rolling form absorb an absence within a few games, and the market prices the
rest by tip-off. Post-hoc availability data carries no information the closing line
lacks; what would carry it is *speed* (knowing before the line moves), which box scores
cannot provide by construction. The infrastructure stays in the codebase (`fetch --box`,
`BoxEngine`, `fetch_injuries`) as groundwork for player-level modeling and prop markets.

## The opening-line finding (2026-11-24): one validated edge

Every negative result above is against the *closing* line. Against the *opening* total
— the price before the market corrects it — the model carries real information, and the
finding replicates out-of-sample across both data sources:

| era | games (reg. season, walk-forward) | line closed toward model (dis ≥3) | CLV/bet | ROI vs opener (−110) |
|---|---|---|---|---|
| 2014–2021 (archive opens) | 9,517 | 64.0% of 2,842 moves | +1.05 pts | ≈ breakeven at 3+, +4.5% at 5+ |
| 2022–2026 (ESPN opens) | 3,951 | **72.3%** of 1,672 moves | **+2.42 pts** | **+4.2%** at 3+, **+11.1% ± 6.1%** at 5+ |

At 5+ points of disagreement in the modern era the line closes toward the model 79.6%
of the time; corr(model disagreement, open→close movement) = +0.52; every season
2023–2026 individually shows the effect (63–82%). Spreads show it weakly (~56%).
Interpretation: openers are set before the market fully prices the current scoring
environment; the model's pace/O-D features track exactly that. It cannot beat where the
line finishes, but it knows where the line is going.

Caveats that keep this honest: opener prices are assumed −110 (archive stores none);
ESPN's stored "open" is one book's first posted line, whose exact posting time we cannot
verify; openers have lower betting limits than closers; and the edge is perishable by
construction — it exists only in the window after lines post and decays as the market
corrects. The `openers` command operationalizes it: scan soon after lines post, flag
totals with 4+ points of disagreement, log every quote, and auto-score the live CLV
record as closes land. The live record, not the backtest, is the ongoing proof.

## Where a real edge would have to come from

In rough order of expected value per unit of effort (updated after the availability
experiment):

1. **Line shopping across books** — mechanical, model-free EV of ~1-2% on the best price
   of 5+ books; the parser is provider-agnostic and The Odds API slots in directly. Now
   clearly the top item: it needs no forecasting edge at all.
2. **Early/opening lines and derivatives** — this backtest proves nothing about softer
   prices: openers, player props, alternate lines, live betting. The box-score layer
   built for the availability experiment is the data foundation player props need.
3. **Injury news faster than the line moves** — still the gap's cause, but measured
   above: post-hoc availability doesn't help; only a timestamped feed beating the line
   move would, and that is infrastructure, not modeling.
4. **CLV tracking as the success metric** — join `scan` CSVs against the close a day
   later; beating the close consistently is statistically visible within weeks, PnL only
   after thousands of bets.

Until one of those moves w above zero, the only +EV action this tool endorses is not
betting.
