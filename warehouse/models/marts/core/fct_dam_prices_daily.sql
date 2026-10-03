-- Day-ahead prices by Pacific operating day: level, on-peak level, range, negative hours and
-- the TB4 spread (mean of the four highest hourly prices minus mean of the four lowest), the
-- figure battery_sim.py prints as the arbitrage opportunity. Days with fewer than eight hours
-- (the partial edge days of the cache) get no spread.
with ranked as (
    select
        node,
        opr_date,
        he_pt,
        lmp_usd_mwh,
        row_number() over (partition by node, opr_date order by lmp_usd_mwh desc, ts_utc) as rank_high,
        row_number() over (partition by node, opr_date order by lmp_usd_mwh asc, ts_utc)  as rank_low
    from {{ ref('fct_dam_prices_hourly') }}
),

daily as (
    select
        node,
        opr_date,
        count(*)                                                 as n_hours,
        avg(lmp_usd_mwh)                                         as lmp_avg_usd_mwh,
        avg(lmp_usd_mwh) filter (where he_pt between 7 and 22)   as lmp_onpeak_avg_usd_mwh,
        min(lmp_usd_mwh)                                         as lmp_min_usd_mwh,
        max(lmp_usd_mwh)                                         as lmp_max_usd_mwh,
        count(*) filter (where lmp_usd_mwh < 0)                  as n_negative_hours,
        avg(lmp_usd_mwh) filter (where rank_high <= 4)           as top4_avg_usd_mwh,
        avg(lmp_usd_mwh) filter (where rank_low <= 4)            as bottom4_avg_usd_mwh
    from ranked
    group by node, opr_date
)

select
    d.node,
    d.opr_date,
    cast(d.n_hours as integer)          as n_hours,
    c.hours_in_day,
    d.n_hours = c.hours_in_day          as is_complete_day,
    d.lmp_avg_usd_mwh,
    d.lmp_onpeak_avg_usd_mwh,
    d.lmp_min_usd_mwh,
    d.lmp_max_usd_mwh,
    cast(d.n_negative_hours as integer) as n_negative_hours,
    case when d.n_hours >= 8 then d.top4_avg_usd_mwh - d.bottom4_avg_usd_mwh end as tb4_spread_usd_mwh
from daily d
join {{ ref('dim_date') }} c using (opr_date)
