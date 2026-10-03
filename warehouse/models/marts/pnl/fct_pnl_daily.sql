-- One row per position-day: the spine of position-days LEFT JOINed to the ledger rolled up.
-- A day on which the LP sat idle, no bid cleared or every daylight hour was curtailed has no
-- ledger line but keeps its row with zero energy and zero dollars once its prices exist. A day
-- with any unsettled line, or a position hour without the price its book settles on, has
-- NULL dollars (never a partial sum) and moves pending -> provisional -> settled as prices
-- arrive and become final.
with lines as (
    select
        opr_date,
        book,
        strategy_id,
        asset_id,
        forecast_source,
        count(*)                                                        as n_lines,
        count(*) filter (where not is_settled)                          as n_unsettled_lines,
        coalesce(bool_or(price_status = 'provisional'), false)          as has_provisional_price,
        coalesce(sum(energy_mwh) filter (where is_cash and energy_mwh > 0), 0.0)  as energy_sold_mwh,
        coalesce(-sum(energy_mwh) filter (where is_cash and energy_mwh < 0), 0.0) as energy_bought_mwh,
        coalesce(sum(amount_usd) filter (where charge_type = 'DA_ENERGY'), 0.0)  as da_energy_usd,
        coalesce(sum(amount_usd) filter (where charge_type = 'RT_FMM'), 0.0)     as rt_energy_usd,
        coalesce(sum(amount_usd) filter (where is_cash), 0.0)                    as market_revenue_usd,
        coalesce(sum(amount_usd) filter (where not is_cash), 0.0)                as degradation_usd,
        coalesce(sum(amount_usd), 0.0)                                           as net_pnl_usd
    from {{ ref('fct_settlement_hourly') }}
    group by opr_date, book, strategy_id, asset_id, forecast_source
),

joined as (
    select
        p.opr_date,
        p.book,
        p.strategy_id,
        p.asset_id,
        p.forecast_source,
        p.node,
        s.role                                              as strategy_role,
        s.is_book_of_record,
        p.n_position_hours                                  as n_hours,
        cast(coalesce(l.n_lines, 0) as integer)             as n_lines,
        cast(coalesce(l.n_unsettled_lines, 0) as integer)   as n_unsettled_lines,
        p.has_all_prices and coalesce(l.n_unsettled_lines, 0) = 0 as is_fully_settled,
        coalesce(l.has_provisional_price, false)            as has_provisional_price,
        coalesce(l.energy_sold_mwh, 0.0)                    as energy_sold_mwh,
        coalesce(l.energy_bought_mwh, 0.0)                  as energy_bought_mwh,
        coalesce(l.da_energy_usd, 0.0)                      as da_energy_usd,
        coalesce(l.rt_energy_usd, 0.0)                      as rt_energy_usd,
        coalesce(l.market_revenue_usd, 0.0)                 as market_revenue_usd,
        coalesce(l.degradation_usd, 0.0)                    as degradation_usd,
        coalesce(l.net_pnl_usd, 0.0)                        as net_pnl_usd
    from {{ ref('int_pnl__position_days') }} p
    join {{ ref('dim_strategy') }} s on s.strategy_id = p.strategy_id
    left join lines l
      on l.opr_date = p.opr_date
     and l.book = p.book
     and l.strategy_id = p.strategy_id
     and l.asset_id = p.asset_id
     and l.forecast_source = p.forecast_source
)

select
    {{ dbt_utils.generate_surrogate_key(['opr_date', 'book', 'strategy_id', 'asset_id', 'forecast_source']) }} as pnl_daily_id,
    opr_date,
    book,
    strategy_id,
    asset_id,
    forecast_source,
    node,
    strategy_role,
    is_book_of_record,
    n_hours,
    n_lines,
    n_unsettled_lines,
    is_fully_settled,
    has_provisional_price,
    case when not is_fully_settled then 'pending'
         when has_provisional_price then 'provisional'
         else 'settled' end                                       as settlement_status,
    energy_sold_mwh,
    energy_bought_mwh,
    case when is_fully_settled then da_energy_usd end             as da_energy_usd,
    case when is_fully_settled then rt_energy_usd end             as rt_energy_usd,
    case when is_fully_settled then market_revenue_usd end        as market_revenue_usd,
    case when is_fully_settled then degradation_usd end           as degradation_usd,
    case when is_fully_settled then net_pnl_usd end               as net_pnl_usd,
    true                                                          as is_simulated
from joined
