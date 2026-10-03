-- The storage book's daily net PnL equals battery_sim.settle on the same schedule within one
-- cent, per asset, strategy, source and day, idle days included; a day whose settlement is
-- unknown in Python (prices missing) is pending in the warehouse and the reverse.
select
    c.asset_id,
    c.strategy_id,
    c.forecast_source,
    c.target_date,
    c.settle_usd,
    d.net_pnl_usd,
    d.settlement_status
from {{ ref('stg_positions__battery_dispatch_control') }} c
left join {{ ref('fct_pnl_daily') }} d
  on d.book = 'storage'
 and d.asset_id = c.asset_id
 and d.strategy_id = c.strategy_id
 and d.forecast_source = c.forecast_source
 and d.opr_date = c.target_date
where d.opr_date is null
   or (c.settle_usd is null) <> (d.net_pnl_usd is null)
   or abs(d.net_pnl_usd - c.settle_usd) > 0.01
