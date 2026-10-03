-- Every ledger day has a position-day in the spine, so no dollars can vanish from the daily
-- table. The one documented exception is a supply day on which the priced generation hours
-- number fewer than the day's hours: the day-ahead cache's first and last Pacific days are
-- partial, the supply ledger prices the hours it has, and the spine keeps such a part-day out
-- of the daily table on purpose (a 17-hour day must not become a settled day with a 17-hour
-- revenue).
with ledger_days as (
    select opr_date, book, strategy_id, asset_id, forecast_source
    from {{ ref('fct_settlement_hourly') }}
    group by opr_date, book, strategy_id, asset_id, forecast_source
),

supply_hours as (
    select
        h.opr_date,
        d.strategy_id,
        d.resource_id                 as asset_id,
        count(*)                      as n_priced_hours,
        any_value(h.hours_in_day)     as hours_in_day
    from {{ ref('int_supply__delivered_hourly') }} d
    join {{ ref('dim_hour') }} h on h.ts_utc = d.ts_utc
    group by h.opr_date, d.strategy_id, d.resource_id
)

select l.*, s.n_priced_hours, s.hours_in_day
from ledger_days l
left join {{ ref('int_pnl__position_days') }} p
  on p.opr_date = l.opr_date and p.book = l.book and p.strategy_id = l.strategy_id
 and p.asset_id = l.asset_id and p.forecast_source = l.forecast_source
left join supply_hours s
  on l.book = 'supply' and s.opr_date = l.opr_date
 and s.strategy_id = l.strategy_id and s.asset_id = l.asset_id
where p.opr_date is null
  and not coalesce(s.n_priced_hours < s.hours_in_day, false)
