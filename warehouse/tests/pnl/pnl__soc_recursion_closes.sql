-- The state of charge closes every day: soc_t = soc_{t-1} + sqrt(rte) * charge - discharge /
-- sqrt(rte) hour by hour (1e-6), the day starts and ends at soc0 (1e-4 MWh), and daily
-- discharge respects the throughput cap cycles_per_day * energy_mwh (1e-5).
with steps as (
    select
        d.asset_id, d.strategy_id, d.forecast_source, d.opr_date, d.ts_utc, d.hour_seq,
        d.soc_mwh,
        lag(d.soc_mwh) over (partition by d.asset_id, d.strategy_id, d.forecast_source, d.opr_date
                             order by d.ts_utc)                         as soc_before,
        a.soc0_frac * a.energy_mwh                                      as soc_start,
        sqrt(a.rte) * d.charge_mw - d.discharge_mw / sqrt(a.rte)        as step,
        d.discharge_mw,
        a.cycles_per_day * a.energy_mwh                                 as cap_mwh,
        count(*) over (partition by d.asset_id, d.strategy_id, d.forecast_source, d.opr_date)
                                                                        as n_hours
    from {{ ref('fct_storage_dispatch_hourly') }} d
    join {{ ref('battery_assets') }} a using (asset_id)
)

select asset_id, strategy_id, forecast_source, opr_date, 'recursion' as problem
from steps
where abs(soc_mwh - coalesce(soc_before, soc_start) - step) > 1e-6

union all

select asset_id, strategy_id, forecast_source, opr_date, 'terminal state'
from steps
where hour_seq = n_hours and abs(soc_mwh - soc_start) > 1e-4

union all

select asset_id, strategy_id, forecast_source, opr_date, 'throughput cap'
from steps
group by asset_id, strategy_id, forecast_source, opr_date, cap_mwh
having sum(discharge_mw) > cap_mwh + 1e-5
