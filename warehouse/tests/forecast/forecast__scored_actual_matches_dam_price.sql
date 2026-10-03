-- The `actual` the forecaster scored against (aligned positionally when it scored the day)
-- must equal the day-ahead price at the landed instant wherever that price exists: an inner
-- join on principle, since in no production state is a scored day unpriced. Scorecard, reissue
-- and replay rows alike.
with scored as (
    select score_table as source_table, node, ts_utc, actual
    from {{ ref('stg_forecaster__scored_forecasts') }}
    union all
    select 'replay_k' || horizon_days, node, ts_utc, actual
    from {{ ref('stg_forecaster__replay_forecasts') }}
)

select
    s.source_table,
    s.ts_utc,
    s.actual,
    p.lmp_usd_mwh
from scored s
join {{ ref('fct_dam_prices_hourly') }} p using (node, ts_utc)
where s.actual <> p.lmp_usd_mwh
