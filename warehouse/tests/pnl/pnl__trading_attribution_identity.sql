-- premium_flat + hour_shape + selection = gross on every summary row (1e-6).
select
    strategy_id,
    forecast_source,
    window_id,
    fee_scenario_id,
    gross_pnl_usd,
    premium_flat_usd + hour_shape_usd + selection_usd as reassembled
from {{ ref('rpt_trading_strategy_summary') }}
where abs(premium_flat_usd + hour_shape_usd + selection_usd - gross_pnl_usd) > 1e-6
