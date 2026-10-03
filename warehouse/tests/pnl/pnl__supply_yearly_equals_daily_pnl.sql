-- The supply yearly report and the daily PnL table are two roll-ups of the same hours:
-- rpt_supply_resource_yearly sums fct_resource_generation_hourly and fct_pnl_daily is the
-- supply ledger on the position-day spine, both over the Pacific days with a price in every
-- hour that int_supply__delivered_hourly keeps. Per portfolio resource, strategy and Pacific
-- year the two must agree; a residual means one mart counts hours the other does not.
with daily as (
    select
        asset_id             as resource_id,
        strategy_id,
        year(opr_date)       as year,
        sum(net_pnl_usd)     as daily_usd
    from {{ ref('fct_pnl_daily') }}
    where book = 'supply'
    group by asset_id, strategy_id, year(opr_date)
)

select
    y.resource_id, y.strategy_id, y.year,
    y.revenue_usd,
    coalesce(d.daily_usd, 0.0)                      as daily_usd,
    y.revenue_usd - coalesce(d.daily_usd, 0.0)      as residual_usd
from {{ ref('rpt_supply_resource_yearly') }} y
left join daily d
  on d.resource_id = y.resource_id and d.strategy_id = y.strategy_id and d.year = y.year
where y.origin = 'portfolio'
  and abs(y.revenue_usd - coalesce(d.daily_usd, 0.0)) > 1e-6 + 1e-9 * abs(y.revenue_usd)
