-- The daily table equals the ledger rolled up (1e-6) on every fully settled position-day, and
-- a settled position-day without a line carries exactly zero.
with lines as (
    select
        opr_date, book, strategy_id, asset_id, forecast_source,
        count(*)                                           as n_lines,
        sum(amount_usd)                                    as net_pnl_usd,
        sum(amount_usd) filter (where is_cash)             as market_revenue_usd,
        sum(amount_usd) filter (where not is_cash)         as degradation_usd,
        sum(amount_usd) filter (where charge_type = 'DA_ENERGY') as da_energy_usd,
        sum(amount_usd) filter (where charge_type = 'RT_FMM')    as rt_energy_usd
    from {{ ref('fct_settlement_hourly') }}
    group by opr_date, book, strategy_id, asset_id, forecast_source
)

select
    d.opr_date, d.book, d.strategy_id, d.asset_id, d.forecast_source,
    d.n_lines, l.n_lines as ledger_lines,
    d.net_pnl_usd, l.net_pnl_usd as ledger_net_pnl_usd
from {{ ref('fct_pnl_daily') }} d
left join lines l
  on l.opr_date = d.opr_date and l.book = d.book and l.strategy_id = d.strategy_id
 and l.asset_id = d.asset_id and l.forecast_source = d.forecast_source
where d.is_fully_settled
  and (d.n_lines <> coalesce(l.n_lines, 0)
       or abs(d.net_pnl_usd - coalesce(l.net_pnl_usd, 0.0)) > 1e-6
       or abs(d.market_revenue_usd - coalesce(l.market_revenue_usd, 0.0)) > 1e-6
       or abs(d.degradation_usd - coalesce(l.degradation_usd, 0.0)) > 1e-6
       or abs(d.da_energy_usd - coalesce(l.da_energy_usd, 0.0)) > 1e-6
       or abs(d.rt_energy_usd - coalesce(l.rt_energy_usd, 0.0)) > 1e-6)
