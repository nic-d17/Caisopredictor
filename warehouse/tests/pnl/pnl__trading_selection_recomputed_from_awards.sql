-- selection_usd equals an independent sum(a_h * (x_h - block_mean(B(h)))) computed from the
-- hourly awards on the same day set (1e-6): the decomposition identity alone validates
-- nothing, this recomputation does. Written without the summary's intermediate CTEs: one
-- pass over the awards per window and hour block.
with hours as (
    select
        a.strategy_id,
        a.forecast_source,
        d.window_id,
        a.ts_utc,
        any_value(a.hour_block)      as hour_block,
        any_value(a.dart_usd_mwh)    as x_h,
        sum(a.position_mw)           as a_h
    from {{ ref('fct_virtual_awards_hourly') }} a
    join {{ ref('int_pnl__trading_days') }} d
      on d.opr_date = a.opr_date
     and {{ window_applies('d.basis', 'a.forecast_source') }}
    group by a.strategy_id, a.forecast_source, d.window_id, a.ts_utc
),

centred as (
    select
        strategy_id,
        forecast_source,
        window_id,
        a_h * (x_h - avg(x_h) over (partition by strategy_id, forecast_source, window_id, hour_block))
            as selection_h
    from hours
),

recomputed as (
    select strategy_id, forecast_source, window_id, sum(selection_h) as selection_usd
    from centred
    group by strategy_id, forecast_source, window_id
)

select
    s.strategy_id,
    s.forecast_source,
    s.window_id,
    s.selection_usd,
    r.selection_usd as recomputed_usd
from {{ ref('rpt_trading_strategy_summary') }} s
left join recomputed r using (strategy_id, forecast_source, window_id)
where r.selection_usd is null
   or abs(s.selection_usd - r.selection_usd) > 1e-6
