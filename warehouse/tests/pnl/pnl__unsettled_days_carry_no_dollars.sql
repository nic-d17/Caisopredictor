-- A position-day that is not fully settled carries null dollars (never a partial sum) and is
-- pending; a fully settled day carries dollars and is provisional or settled; every supply
-- position-day spans the whole Pacific day.
select
    d.opr_date, d.book, d.strategy_id, d.asset_id, d.forecast_source,
    d.n_hours, d.is_fully_settled, d.settlement_status, d.net_pnl_usd
from {{ ref('fct_pnl_daily') }} d
join {{ ref('dim_date') }} c using (opr_date)
where (not d.is_fully_settled
       and (d.net_pnl_usd is not null or d.market_revenue_usd is not null
            or d.degradation_usd is not null or d.da_energy_usd is not null
            or d.rt_energy_usd is not null or d.settlement_status <> 'pending'))
   or (d.is_fully_settled
       and (d.net_pnl_usd is null or d.settlement_status = 'pending'
            or (d.settlement_status = 'provisional') <> d.has_provisional_price))
   or (d.book = 'supply' and d.n_hours <> c.hours_in_day)
   or (d.book = 'storage' and d.n_hours <> c.hours_in_day)
