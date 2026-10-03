-- The supply yearly report and the daily PnL table count different hours on purpose:
-- rpt_supply_resource_yearly sums every priced hour of a resource, while fct_pnl_daily is
-- built on the position-day spine and carries only Pacific days with a price in every hour,
-- so the day-ahead cache's partial first and last days (the supply ledger prices the hours it
-- has) sit in the yearly report and not in the daily table. This test holds the two to an
-- exact relation per portfolio resource, strategy and Pacific year: the yearly revenue equals
-- the daily table's net PnL plus the ledger amount of the supply days without a spine row. On
-- a year whose cache days are all whole, that second term is zero and the two marts agree.
with daily as (
    select
        asset_id             as resource_id,
        strategy_id,
        year(opr_date)       as year,
        sum(net_pnl_usd)     as daily_usd
    from {{ ref('fct_pnl_daily') }}
    where book = 'supply'
    group by asset_id, strategy_id, year(opr_date)
),

part_days as (
    select
        l.asset_id           as resource_id,
        l.strategy_id,
        year(l.opr_date)     as year,
        sum(l.amount_usd)    as part_day_usd
    from {{ ref('fct_settlement_hourly') }} l
    left join {{ ref('int_pnl__position_days') }} p
      on p.opr_date = l.opr_date and p.book = l.book and p.strategy_id = l.strategy_id
     and p.asset_id = l.asset_id and p.forecast_source = l.forecast_source
    where l.book = 'supply'
      and p.opr_date is null
    group by l.asset_id, l.strategy_id, year(l.opr_date)
)

select
    y.resource_id, y.strategy_id, y.year,
    y.revenue_usd,
    coalesce(d.daily_usd, 0.0)       as daily_usd,
    coalesce(pd.part_day_usd, 0.0)   as part_day_usd,
    y.revenue_usd - coalesce(d.daily_usd, 0.0) - coalesce(pd.part_day_usd, 0.0) as residual_usd
from {{ ref('rpt_supply_resource_yearly') }} y
left join daily d
  on d.resource_id = y.resource_id and d.strategy_id = y.strategy_id and d.year = y.year
left join part_days pd
  on pd.resource_id = y.resource_id and pd.strategy_id = y.strategy_id and pd.year = y.year
where y.origin = 'portfolio'
  and abs(y.revenue_usd - coalesce(d.daily_usd, 0.0) - coalesce(pd.part_day_usd, 0.0))
      > 1e-6 + 1e-9 * abs(y.revenue_usd)
