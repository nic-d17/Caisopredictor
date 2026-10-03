-- The unified settlement ledger: one row per book, strategy, asset, hour and leg.
-- amount_usd = energy_mwh * price_usd_mwh on every line, so PnL is a plain sum.
with lines as (
    select * from {{ ref('int_ledger__trading') }}
    union all by name
    select * from {{ ref('int_ledger__storage') }}
    union all by name
    select * from {{ ref('int_ledger__supply') }}
)

select
    {{ dbt_utils.generate_surrogate_key([
        'l.book', 'l.strategy_id', 'l.asset_id', 'l.forecast_source', 'l.node', 'l.ts_utc',
        'l.charge_type', 'l.leg']) }} as ledger_id,
    l.book,
    l.strategy_id,
    l.asset_id,
    l.forecast_source,
    l.node,
    l.ts_utc,
    h.opr_date,
    h.hour_seq,
    h.he_pt,
    l.charge_type,
    l.leg,
    l.energy_mwh,
    l.price_usd_mwh,
    l.amount_usd,
    l.is_cash,
    l.amount_usd is not null as is_settled,
    l.price_status,
    s.role as strategy_role,
    s.is_book_of_record,
    true as is_simulated
from lines l
join {{ ref('dim_hour') }} h on h.ts_utc = l.ts_utc
join {{ ref('dim_strategy') }} s on s.strategy_id = l.strategy_id
