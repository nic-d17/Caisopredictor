-- Every strategy and asset of the three book ledgers exists in its dimension. The unified
-- ledger inner-joins dim_strategy, so an unknown id there would vanish silently; this test
-- reads the book ledgers themselves.
with lines as (
    select 'trading' as ledger, strategy_id, asset_id from {{ ref('int_ledger__trading') }}
    union all
    select 'storage', strategy_id, asset_id from {{ ref('int_ledger__storage') }}
    union all
    select 'supply', strategy_id, asset_id from {{ ref('int_ledger__supply') }}
),

ids as (
    select ledger, strategy_id, asset_id, count(*) as n_lines
    from lines
    group by ledger, strategy_id, asset_id
)

select i.*
from ids i
left join {{ ref('dim_strategy') }} s using (strategy_id)
left join {{ ref('dim_asset') }} a using (asset_id)
where s.strategy_id is null
   or a.asset_id is null
   or s.book <> i.ledger
   or a.book <> i.ledger
