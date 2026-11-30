> **Archived, 2026-10.** Kept for history. This audit describes the design as it stood at
> commit a316215; every line reference below is dead and the far-bundle price features it
> traces (`lag_7d`, `roll7_mean_far`, `neg_share_30d_far`) are no longer in the far bundle
> (`lag_7d` remains a near-bundle feature; the other two are gone), replaced there by the
> issue-relative features of `build_issue_lag_features`. Its findings were implemented: the
> issue-aware guard (`assert_day_ahead_safe(target, issue=...)`), the backtest truncation
> spot-checks, the DST amendment. Two statements no longer hold as written: the near bundle is
> taken for one day ahead only (`days_ahead <= 1`), so k >= 2 takes the far bundle; and the far
> NaN gate does not refuse k >= 8, since issue-relative features exist at any horizon (`predict`
> prints a note instead). The seam rule it leaves provisional is the rule the forecaster still
> uses. Current, regenerated results are in [`docs/results.md`](../results.md).

# Horizon integrity audit — far-bundle price features at D+k, k ≥ 3

Audited 2026-07-05 against `caiso_dam_estimator.py` (commit a316215).
Convention: issue day I = day predict runs; target T = I + k; DAM prices for
delivery day X publish ~13:00 PT on X−1, so at a 10:00-PT issue moment only
deliveries **through I itself** are published.

## Trace

Bundle routing: k ≥ 3 always takes the far bundle
([caiso_dam_estimator.py:846](caiso_dam_estimator.py#L846) `days_ahead <= 2`
guards the near attempt). The near-only features (`lag_1d`, 24h-shifted
`roll7_mean`, `neg_share_30d`, fuel, ISO) are absent from `FAR_FEATURES` by
construction, so the audit reduces to `build_far_lag_features`
([caiso_dam_estimator.py:482-494](caiso_dam_estimator.py#L482)).

For a target row at UTC hour t of delivery day T = I + k:

| feature | code | value read | source delivery day | published at issue? |
|---|---|---|---|---|
| `lag_7d` | `s.shift(freq="168h")` (:488) | price at t−168h | T−7 = I+(k−7) | ✓ for k ≤ 7 |
| `roll7_mean_far` | `roll7.shift(freq="168h")` (:489-490) | mean over (t−168h−7D, t−168h] | T−14 … T−7 | ✓ for k ≤ 7 |
| `neg_share_30d_far` | `neg30.shift(freq="168h")` (:492-493) | share over (t−168h−30D, t−168h] | T−37 … T−7 | ✓ for k ≤ 7 |
| `lag_1d` | — | **not in the far bundle** | — | n/a |

Training builds the same target-relative values from full history (same
function, [caiso_dam_estimator.py:1152-1154](caiso_dam_estimator.py#L1152)),
and predict feeds it the cache truncated at the target-day boundary
([caiso_dam_estimator.py:836](caiso_dam_estimator.py#L836)); for k ≤ 7 every
value read lies at or before delivery day I, which the physical cache can
contain only in published form. For k ≥ 8 the source day I+(k−7) ≥ I+1 is
unpublished at issue, the cache lacks it, and the far NaN gate refuses.

## Findings

1. **No train/serve skew for k ≤ 7.** Feature definitions are identical in
   training and serving (same builder, same target-relative shifts), and every
   value read at serve time is published at issue. k ≥ 8 fails safe via the
   NaN gate rather than silently degrading.
2. **Information staleness, not leakage.** Anchoring at T−7 wastes freshness at
   low k: at k=3 the deliveries I, I−1, I−2, I−3 (= T−3…T−6) are published and
   unused. An issue-relative design (lag on the last published day + a
   `horizon_days` feature) uses strictly more information at every k < 7.
3. **Guard gap (regression risk).** `assert_day_ahead_safe`
   ([caiso_dam_estimator.py:766](caiso_dam_estimator.py#L766)) anchors at the
   *target* day. At real serve time cache physicality makes that sufficient,
   but as an invariant it is horizon-blind: it would not catch a future edit
   that adds an issue-illegal feature (e.g. `lag_1d`) to `FAR_FEATURES`, and it
   cannot be used for honest historical simulation, where the cache *does*
   contain post-issue data. Needs an issue-aware form.

## Verdict

Not broken today — but finding 2 costs accuracy and finding 3 leaves the
availability rule unenforced at k ≥ 2. Both are addressed by the
issue-relative redesign (horizon-sampled far training set, `horizon_days`
feature, horizon-aware assert).

## Amendment — independent verification found a DST edge-case skew

A 3-angle adversarial verification pass (2 agreed, 1 refuted) produced a
concrete counterexample overturning finding 1 at the DST boundary:
`s.shift(freq="168h")` moves 168 *UTC* hours = 167 *PT clock* hours across a
fall-back week. For HE24 of each of the 7 delivery days after a fall-back,
`lag_7d` (and both rolling-window endpoints) read delivery day **T−6**, which
at a k=7 issue is **I+1 — published 13:00 PT on I, after the 10:00 issue
moment**. Training on full history baked those values in: train/serve skew on
21 rows across Nov 2023/2024/2025 (fit, calibration, or validation windows
depending on cache end). Magnitude is tiny (21 of ~28k rows) but the audit's
blanket "no skew for k ≤ 7" claim was wrong.

The issue-relative redesign eliminates the entire class: `build_issue_lag_features`
does all arithmetic in PT calendar days (same-PT-hour lookup keyed by
(delivery day, hour), regime windows over daily aggregates), so no UTC-hour
shift can straddle a DST transition.

## Weather-vintage convention (Stage B) — the seam rule

Training/backtest weather comes from the Open-Meteo Previous Runs archive,
where `{var}_previous_dayN` at valid time t is the value predicted by the
model run initialized ~24·N hours before t (rounded down to the model-update
grid). For a target day T issued at horizon k (issue day I = T−k, issue moment
~09:00 PT ≈ 16:00 UTC):

- rows with UTC stamp ≤ **16:00 UTC** of delivery day T use **lead k**
  (implied init ≤ 16:00 UTC on I);
- later rows — including the PT-evening hours whose UTC stamps fall on day
  T+1 — use **lead k+1**, whose init precedes the issue by a full day;
- k=7 has no lead-8: those rows ride lead 7 with a ≤ ~15 h init-freshness
  waiver, printed at assembly time.

**Documented latency assumption (provisional seam).** Legality above is
init-based, but *availability* is what matters: model runs publish roughly
3–5 h after initialization, so an init just inside the 16:00 UTC boundary
(e.g. a 12z run, published ~16:20+) was not necessarily servable at issue.
The 16:00 UTC seam is therefore optimistic near the boundary. Validation
plan: every live `predict` persists its fetched frame to `data/wx_snapshots/`;
once a few days accumulate, compare seam-frame reconstructions against the
snapshots to determine (a) which run the live API actually serves at a
~09:00 PT fetch (19–42 h leads if the 12z is up; 25–48 h if it is the 06z)
and (b) whether seam-boundary hours were truly available at issue. If either
disagrees, shift `SEAM_UTC_HOUR` earlier, retrain, and record the adjustment
here.

The vintage tripwire lives in `select_issue_vintage` (raises on horizon < 1,
horizon > 7, or missing lead columns); runtime frames carry no init
timestamps, so bundles declare `weather_source`/`weather_lead` and predict
warns when serving an ERA5-certified bundle.

### Seam validation status (2026-07-05): PRELIMINARY, pending

Snapshots available: 2 fetches, both on PT day 2026-07-05 (16:14 and 17:04 PT)
— below the 3-distinct-day threshold, so no seam adjustment or retrain
decision yet. Preliminary single-snapshot comparison (16:14 PT fetch for
target 2026-07-06, 96 archive-covered hours): the live frame matches
**lead 1** at every covered target-day hour (normalized deviation 0.39 vs
0.67/0.66 for leads 2/3). Consistent with the seam arithmetic for a
late-afternoon fetch; **non-decisive for the ~09:00 PT boundary question**,
since by 23Z the post-16:00-UTC runs are published regardless. Re-run once
three distinct fetch days exist, ideally including a fetch near 09:00 PT.
