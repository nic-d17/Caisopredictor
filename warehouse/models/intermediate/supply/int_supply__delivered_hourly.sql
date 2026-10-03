-- Simulated generation settled against the day-ahead price under each supply strategy's offer
-- floor. Inner join to the prices: an hour without a DA price is not a position, and only
-- Pacific days with a price in every hour are positions. Cross join to the supply strategies:
-- the floor is a property of the strategy, so changing it needs no re-simulation. Supply
-- delivers at price >= floor (a zero-price hour is delivered at zero revenue); the trading
-- book clears on a strict inequality.
with strategies as (
    select strategy_id, offer_floor_usd_mwh
    from {{ ref('dim_strategy') }}
    where book = 'supply'
),

priced as (
    select
        g.resource_id,
        g.ts_utc,
        r.node,
        g.potential_mw,
        p.lmp_usd_mwh
    from {{ ref('stg_resources__generation') }} g
    join {{ ref('stg_resources__registry') }} r using (resource_id)
    join {{ ref('fct_dam_prices_hourly') }} p on p.node = r.node and p.ts_utc = g.ts_utc
    join {{ ref('dim_hour') }} h on h.ts_utc = g.ts_utc
    -- A supply position is a whole Pacific day: the cache's first and last days are partial
    -- (requests end at UTC midnight), and a part-day is priced nowhere, so the ledger, the
    -- daily PnL spine and the yearly report count the same hours.
    qualify count(*) over (partition by g.resource_id, h.opr_date) = h.hours_in_day
),

delivered as (
    select
        g.resource_id,
        s.strategy_id,
        g.ts_utc,
        g.node,
        g.potential_mw,
        case when s.offer_floor_usd_mwh is null or g.lmp_usd_mwh >= s.offer_floor_usd_mwh
             then g.potential_mw else 0.0 end as delivered_mw,
        g.lmp_usd_mwh as da_lmp_usd_mwh,
        s.offer_floor_usd_mwh
    from priced g
    cross join strategies s
)

select
    resource_id,
    strategy_id,
    ts_utc,
    node,
    potential_mw,
    delivered_mw,
    potential_mw - delivered_mw as curtailed_mw,
    da_lmp_usd_mwh,
    offer_floor_usd_mwh
from delivered
