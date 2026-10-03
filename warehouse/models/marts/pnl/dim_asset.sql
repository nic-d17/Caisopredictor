-- Everything that holds a position: the batteries of the battery_assets seed, every simulated
-- resource in the landed registry (portfolio and ad hoc), and the trading book's 1 MW virtual
-- position, which is not a physical asset and exists only here and in the trading ledger.
select
    asset_id,
    cast('battery' as varchar)        as asset_type,
    cast('storage' as varchar)        as book,
    node,
    power_mw                          as capacity_mw,
    energy_mwh,
    cast('battery_assets' as varchar) as origin,
    description
from {{ ref('battery_assets') }}

union all

select
    resource_id                       as asset_id,
    technology                        as asset_type,
    cast('supply' as varchar)         as book,
    node,
    ac_mw                             as capacity_mw,
    cast(null as double)              as energy_mwh,
    origin,
    concat(technology, ' at ', site, ', ', cast(ac_mw as integer), ' MWac, simulated')
                                      as description
from {{ ref('stg_resources__registry') }}

union all

select
    cast('virtual_sp15_1mw' as varchar)  as asset_id,
    cast('virtual' as varchar)           as asset_type,
    cast('trading' as varchar)           as book,
    cast('{{ var("node") }}' as varchar) as node,
    cast(1.0 as double)                  as capacity_mw,
    cast(null as double)                 as energy_mwh,
    cast('trading_book' as varchar)      as origin,
    cast('1 MW of convergence bids at the SP15 trading hub: a paper position, not a resource'
         as varchar)                     as description
