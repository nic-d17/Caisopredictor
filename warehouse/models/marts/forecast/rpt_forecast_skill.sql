-- Forecast skill per source, horizon and closed evaluation window. Which days a window covers
-- comes from dim_window_day, where basis = forecast_source (replay windows score the replay,
-- the live window scores the live record). Errors are hour-weighted over the days the window
-- actually holds; n_days against n_days_in_window and the first and last date say how much of
-- the window that is.
with days as (
    select
        e.forecast_source,
        e.horizon_days,
        e.node,
        w.window_id,
        w.n_days_in_window,
        e.opr_date,
        e.n_hours,
        e.mae_usd_mwh,
        e.bias_usd_mwh,
        e.coverage_p10_p90,
        e.mae_naive_recent_usd_mwh,
        e.n_hours_naive_recent,
        e.mae_naive_weekly_usd_mwh,
        e.n_hours_naive_weekly
    from {{ ref('fct_forecast_error_daily') }} e
    join {{ ref('dim_window_day') }} w
        on w.opr_date = e.opr_date
       and w.basis = e.forecast_source
)

select
    forecast_source,
    horizon_days,
    window_id,
    node,
    cast(count(*) as integer)                 as n_days,
    any_value(n_days_in_window)               as n_days_in_window,
    min(opr_date)                             as first_date,
    max(opr_date)                             as last_date,
    cast(sum(n_hours) as integer)             as n_hours,
    sum(mae_usd_mwh * n_hours) / sum(n_hours) as mae_usd_mwh,
    sum(mae_naive_recent_usd_mwh * n_hours_naive_recent) / sum(n_hours_naive_recent)
                                              as mae_naive_recent_usd_mwh,
    sum(mae_naive_weekly_usd_mwh * n_hours_naive_weekly) / sum(n_hours_naive_weekly)
                                              as mae_naive_weekly_usd_mwh,
    sum(bias_usd_mwh * n_hours) / sum(n_hours) as bias_usd_mwh,
    sum(coverage_p10_p90 * n_hours) / sum(n_hours) as coverage_p10_p90,
    median(mae_usd_mwh)                       as median_daily_mae_usd_mwh,
    cast(count(*) filter (where mae_usd_mwh < mae_naive_recent_usd_mwh) as integer)
                                              as days_beating_naive_recent
from days
group by forecast_source, horizon_days, window_id, node
