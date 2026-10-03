-- One row per operating date, book, strategy, asset and forecast source: the daily PnL table.
-- A day with any unsettled line has NULL dollars, never a partial sum, and moves
-- pending -> provisional -> settled as prices arrive and become final.
select
    {{ dbt_utils.generate_surrogate_key(['opr_date', 'book', 'strategy_id', 'asset_id', 'forecast_source']) }} as pnl_daily_id,
    opr_date,
    book,
    strategy_id,
    asset_id,
    forecast_source,
    any_value(node)                                          as node,
    any_value(strategy_role)                                 as strategy_role,
    bool_or(is_book_of_record)                               as is_book_of_record,
    cast(count(distinct ts_utc) as integer)                  as n_hours,
    cast(count(*) as integer)                                as n_lines,
    cast(count(*) filter (where not is_settled) as integer)  as n_unsettled_lines,
    count(*) filter (where not is_settled) = 0               as is_fully_settled,
    coalesce(bool_or(price_status = 'provisional'), false)   as has_provisional_price,
    case when count(*) filter (where not is_settled) > 0 then 'pending'
         when coalesce(bool_or(price_status = 'provisional'), false) then 'provisional'
         else 'settled' end                                   as settlement_status,
    coalesce(sum(energy_mwh) filter (where is_cash and energy_mwh > 0), 0.0)  as energy_sold_mwh,
    coalesce(-sum(energy_mwh) filter (where is_cash and energy_mwh < 0), 0.0) as energy_bought_mwh,
    case when count(*) filter (where not is_settled) = 0
         then coalesce(sum(amount_usd) filter (where charge_type = 'DA_ENERGY'), 0.0) end as da_energy_usd,
    case when count(*) filter (where not is_settled) = 0
         then coalesce(sum(amount_usd) filter (where charge_type = 'RT_FMM'), 0.0) end    as rt_energy_usd,
    case when count(*) filter (where not is_settled) = 0
         then coalesce(sum(amount_usd) filter (where is_cash), 0.0) end                   as market_revenue_usd,
    case when count(*) filter (where not is_settled) = 0
         then coalesce(sum(amount_usd) filter (where not is_cash), 0.0) end               as degradation_usd,
    case when count(*) filter (where not is_settled) = 0
         then sum(amount_usd) end                                                         as net_pnl_usd,
    true as is_simulated
from {{ ref('fct_settlement_hourly') }}
group by opr_date, book, strategy_id, asset_id, forecast_source
