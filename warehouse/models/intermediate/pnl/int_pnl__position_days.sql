-- The spine of the daily PnL table: one row per position-day of every book, whether or not
-- the day produced a ledger line. The ledger omits lines with zero energy, so without this
-- spine a day on which the LP sat idle, no bid cleared or every daylight hour was curtailed
-- would vanish from the daily table and from every per-day figure (the perfect-foresight
-- battery is idle on seven days of the price history to date, five of them in 2025).
--
-- Storage: every row of the dispatch control table. Trading: every distinct bid day of a
-- strategy and source. Supply: every Pacific day on which a portfolio resource has a priced
-- hour for every hour of the day: the day-ahead cache's first and last Pacific days are
-- partial (requests end at UTC midnight), and a partial day must not become a settled
-- position-day with a part-day revenue.
--
-- has_all_prices: every position hour has the price its book settles on (storage and supply:
-- the day-ahead price; trading: the day-ahead price and the four fifteen-minute intervals).
with storage as (
    select
        c.target_date                                           as opr_date,
        cast('storage' as varchar)                              as book,
        c.strategy_id,
        c.asset_id,
        c.forecast_source,
        any_value(a.node)                                       as node,
        cast(any_value(c.n_hours) as integer)                   as n_position_hours,
        count(p.ts_utc) = any_value(c.n_hours)                  as has_all_prices
    from {{ ref('stg_positions__battery_dispatch_control') }} c
    join {{ ref('battery_assets') }} a using (asset_id)
    left join {{ ref('stg_positions__battery_dispatch') }} d
      on d.asset_id = c.asset_id
     and d.strategy_id = c.strategy_id
     and d.forecast_source = c.forecast_source
     and d.target_date = c.target_date
    left join {{ ref('fct_dam_prices_hourly') }} p
      on p.node = a.node
     and p.ts_utc = d.ts_utc
    group by c.target_date, c.strategy_id, c.asset_id, c.forecast_source
),

trading as (
    select
        b.target_date                                           as opr_date,
        cast('trading' as varchar)                              as book,
        b.strategy_id,
        cast('virtual_sp15_1mw' as varchar)                     as asset_id,
        b.forecast_source,
        any_value(b.node)                                       as node,
        cast(count(distinct b.ts_utc) as integer)               as n_position_hours,
        bool_and(b.da_lmp_usd_mwh is not null and b.rt_fmm_lmp_usd_mwh is not null)
                                                                as has_all_prices
    from {{ ref('int_trading__cleared_bids') }} b
    group by b.target_date, b.strategy_id, b.forecast_source
),

supply as (
    select
        h.opr_date,
        cast('supply' as varchar)                               as book,
        d.strategy_id,
        d.resource_id                                           as asset_id,
        cast('none' as varchar)                                 as forecast_source,
        any_value(d.node)                                       as node,
        cast(any_value(h.hours_in_day) as integer)              as n_position_hours,
        true                                                    as has_all_prices
    from {{ ref('int_supply__delivered_hourly') }} d
    join {{ ref('stg_resources__registry') }} r using (resource_id)
    join {{ ref('dim_hour') }} h on h.ts_utc = d.ts_utc
    where r.origin = 'portfolio'
    group by h.opr_date, d.strategy_id, d.resource_id
    having count(*) = any_value(h.hours_in_day)
)

select * from storage
union all
select * from trading
union all
select * from supply
