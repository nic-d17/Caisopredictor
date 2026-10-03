-- Perfect foresight is an upper bound on every day: no storage strategy settles above the
-- schedule optimised on the actual prices (tolerance 1e-4, the simulator's own gate).
with daily as (
    select asset_id, strategy_id, forecast_source, opr_date, net_pnl_usd
    from {{ ref('fct_pnl_daily') }}
    where book = 'storage' and is_fully_settled
)

select
    s.asset_id,
    s.strategy_id,
    s.forecast_source,
    s.opr_date,
    s.net_pnl_usd,
    b.net_pnl_usd as perfect_foresight_usd
from daily s
join daily b
  on b.asset_id = s.asset_id
 and b.opr_date = s.opr_date
 and b.strategy_id = 'perfect_foresight'
where s.strategy_id <> 'perfect_foresight'
  and s.net_pnl_usd > b.net_pnl_usd + 1e-4
