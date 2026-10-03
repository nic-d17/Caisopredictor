-- Settlement lines of the storage book: the committed schedule as a day-ahead schedule
-- delivered exactly (tariff 11.2; no real-time deviation, so no real-time line). Discharge and
-- charge are separate DA_ENERGY lines, because the LP can do both in one hour at deeply
-- negative prices and degradation applies to discharge only; degradation is a non-cash
-- DEGRADATION line at minus the asset's $/MWh. A day whose day-ahead prices are not in the
-- cache yet keeps its energy lines with a null price and amount (price_status missing).
-- Hours without energy produce no line; the daily table keeps the day through its spine.
-- Over a day the lines sum to sum(da * (d - c)) - deg * sum(d) = battery_sim.settle.
with priced as (
    select
        d.asset_id,
        d.strategy_id,
        d.forecast_source,
        d.node,
        d.ts_utc,
        d.charge_mw,
        d.discharge_mw,
        a.degradation_usd_mwh,
        p.lmp_usd_mwh as da_lmp_usd_mwh,
        case when p.lmp_usd_mwh is null then 'missing' else 'first_fetch' end as da_price_status
    from {{ ref('stg_positions__battery_dispatch') }} d
    join {{ ref('battery_assets') }} a using (asset_id)
    left join {{ ref('fct_dam_prices_hourly') }} p
      on p.node = d.node
     and p.ts_utc = d.ts_utc
)

select
    cast('storage' as varchar)               as book,
    strategy_id,
    asset_id,
    forecast_source,
    node,
    ts_utc,
    cast('DA_ENERGY' as varchar)             as charge_type,
    cast('discharge' as varchar)             as leg,
    discharge_mw                             as energy_mwh,
    da_lmp_usd_mwh                           as price_usd_mwh,
    discharge_mw * da_lmp_usd_mwh            as amount_usd,
    true                                     as is_cash,
    cast(da_price_status as varchar)         as price_status
from priced
where discharge_mw > 1e-9

union all

select
    cast('storage' as varchar)               as book,
    strategy_id,
    asset_id,
    forecast_source,
    node,
    ts_utc,
    cast('DA_ENERGY' as varchar)             as charge_type,
    cast('charge' as varchar)                as leg,
    -charge_mw                               as energy_mwh,
    da_lmp_usd_mwh                           as price_usd_mwh,
    -charge_mw * da_lmp_usd_mwh              as amount_usd,
    true                                     as is_cash,
    cast(da_price_status as varchar)         as price_status
from priced
where charge_mw > 1e-9

union all

select
    cast('storage' as varchar)               as book,
    strategy_id,
    asset_id,
    forecast_source,
    node,
    ts_utc,
    cast('DEGRADATION' as varchar)           as charge_type,
    cast('degradation' as varchar)           as leg,
    discharge_mw                             as energy_mwh,
    -degradation_usd_mwh                     as price_usd_mwh,
    -discharge_mw * degradation_usd_mwh      as amount_usd,
    false                                    as is_cash,
    cast('not_applicable' as varchar)        as price_status
from priced
where discharge_mw > 1e-9
