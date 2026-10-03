-- Settlement lines of the trading book: two per cleared virtual bid (hourly, so MW = MWh).
-- The award leg is paid the cleared day-ahead price (tariff 11.3, CC 6013); the liquidation
-- leg buys the position back at the simple mean of the four fifteen-minute prices of the hour
-- (CC 6473), and carries a null price and amount until all four exist: an unsettled hour is
-- never a zero. Bids that did not clear, and bids whose clearing is unknown, have no line.
with cleared as (
    select *
    from {{ ref('int_trading__cleared_bids') }}
    where position_mw <> 0
)

select
    cast('trading' as varchar)              as book,
    strategy_id,
    cast('virtual_sp15_1mw' as varchar)     as asset_id,
    forecast_source,
    node,
    ts_utc,
    cast('DA_ENERGY' as varchar)            as charge_type,
    cast('award' as varchar)                as leg,
    position_mw                             as energy_mwh,
    da_lmp_usd_mwh                          as price_usd_mwh,
    position_mw * da_lmp_usd_mwh            as amount_usd,
    true                                    as is_cash,
    cast('first_fetch' as varchar)          as price_status
from cleared

union all

select
    cast('trading' as varchar)              as book,
    strategy_id,
    cast('virtual_sp15_1mw' as varchar)     as asset_id,
    forecast_source,
    node,
    ts_utc,
    cast('RT_FMM' as varchar)               as charge_type,
    cast('liquidation' as varchar)          as leg,
    -position_mw                            as energy_mwh,
    rt_fmm_lmp_usd_mwh                      as price_usd_mwh,
    -position_mw * rt_fmm_lmp_usd_mwh       as amount_usd,
    true                                    as is_cash,
    rt_price_status                         as price_status
from cleared
