-- Settlement lines of the supply book: one DA_ENERGY / generation line per portfolio resource,
-- supply strategy and hour in which energy was delivered. Lines with zero energy are omitted
-- (the daily table keeps the day through its position spine). Ad hoc resources never reach the
-- books. Day-ahead prices are fetched once and never re-read, hence price_status first_fetch.
select
    cast('supply' as varchar)         as book,
    d.strategy_id,
    d.resource_id                     as asset_id,
    cast('none' as varchar)           as forecast_source,
    d.node,
    d.ts_utc,
    cast('DA_ENERGY' as varchar)      as charge_type,
    cast('generation' as varchar)     as leg,
    d.delivered_mw                    as energy_mwh,
    d.da_lmp_usd_mwh                  as price_usd_mwh,
    d.delivered_mw * d.da_lmp_usd_mwh as amount_usd,
    true                              as is_cash,
    cast('first_fetch' as varchar)    as price_status
from {{ ref('int_supply__delivered_hourly') }} d
join {{ ref('stg_resources__registry') }} r using (resource_id)
where r.origin = 'portfolio'
  and d.delivered_mw > 0
