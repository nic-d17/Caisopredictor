-- One row per forecast source, horizon, node and Pacific day whose every hour is skill-eligible
-- (out of sample, the day complete, a price for every hour). The baseline errors average over
-- the hours where the baseline exists (the hour after spring-forward has none), and the hour
-- counts are kept so that a window figure can weight days exactly.
with per_day as (
    select
        forecast_source,
        horizon_days,
        node,
        opr_date,
        count(*)                                           as n_rows,
        count(actual_usd_mwh)                              as n_hours,
        bool_and(is_skill_eligible)                        as all_hours_eligible,
        avg(abs_error_usd_mwh)                             as mae_usd_mwh,
        avg(error_usd_mwh)                                 as bias_usd_mwh,
        avg(cast(in_band as double))                       as coverage_p10_p90,
        count(naive_recent_usd_mwh)                        as n_hours_naive_recent,
        avg(abs(naive_recent_usd_mwh - actual_usd_mwh))    as mae_naive_recent_usd_mwh,
        count(naive_weekly_usd_mwh)                        as n_hours_naive_weekly,
        avg(abs(naive_weekly_usd_mwh - actual_usd_mwh))    as mae_naive_weekly_usd_mwh
    from {{ ref('fct_forecast_error_hourly') }}
    group by forecast_source, horizon_days, node, opr_date
)

select
    d.forecast_source,
    d.horizon_days,
    d.node,
    d.opr_date,
    cast(d.n_hours as integer)              as n_hours,
    d.mae_usd_mwh,
    d.bias_usd_mwh,
    d.coverage_p10_p90,
    d.mae_naive_recent_usd_mwh,
    d.mae_naive_weekly_usd_mwh,
    cast(d.n_hours_naive_recent as integer) as n_hours_naive_recent,
    cast(d.n_hours_naive_weekly as integer) as n_hours_naive_weekly
from per_day d
join {{ ref('dim_date') }} c on c.opr_date = d.opr_date
where d.all_hours_eligible
  and d.n_hours = c.hours_in_day
  and d.n_rows = c.hours_in_day
