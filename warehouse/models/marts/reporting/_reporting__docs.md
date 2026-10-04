{% docs reporting__metric_id %}
`<section>.<key path of the source row>.<metric key>`, built by concatenation: the forecast
skill row `(replay, k=1, oos_pristine)` publishes `forecast.replay.k1.oos_pristine.mae`, the
supply row `(solar_mojave_100mw, curtail_negative, 2025)` publishes
`supply.solar_mojave_100mw.curtail_negative.2025.capacity_factor`, the price row for `cy2024`
publishes `prices.cy2024.tb4_spread`. The metric key comes from the `metric_catalog` seed, so a
measure compared with two baselines has two ids (`mae` and `mae_vs_naive_weekly`). The id is
the key the report checker compares by, and the one every README number points at.
{% enddocs %}

{% docs reporting__baseline %}
The number the metric is read against, resolved by the catalog's `baseline_kind`: a `measure`
baseline is another column of the same source row (the naive-recent MAE next to the forecast's
MAE, the flat price next to the realized price); a `strategy` baseline is the same measure of
the strategy named in `baseline_ref` on the same window, asset or year. Null when the metric has
no baseline, and on the baseline strategy's own rows (a figure is not read against itself). One
baseline per row: a second comparison is a second catalog row.
{% enddocs %}
