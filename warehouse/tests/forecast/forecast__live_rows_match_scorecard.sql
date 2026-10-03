-- The scorecard snapshots a forecast's quantiles at scoring time, and a pre-deadline file is
-- never overwritten, so for every live row whose day has been scored the warehouse's
-- quantiles (from the file) must equal the snapshot. An inner join on scored days: the newest
-- issue is unscored every morning.
select
    f.ts_utc,
    f.model_gen,
    s.model_gen as scored_model_gen,
    f.p10, s.p10 as scored_p10,
    f.p50, s.p50 as scored_p50,
    f.p90, s.p90 as scored_p90
from {{ ref('fct_forecast_hourly') }} f
join {{ ref('stg_forecaster__scored_forecasts') }} s
    on s.score_table = 'scorecard'
   and s.node = f.node
   and s.ts_utc = f.ts_utc
where f.forecast_source = 'live'
  and (f.p10 <> s.p10 or f.p50 <> s.p50 or f.p90 <> s.p90 or f.model_gen <> s.model_gen)
