-- No fan-out on the DST days: on 2025-11-02 (25 hours) and 2026-03-08 (23 hours) the ledger
-- holds exactly position rows times legs per book. Trading: two lines per bid with a non-zero
-- award; storage: one per discharging hour, one per charging hour, one degradation per
-- discharging hour; supply: one per delivering hour of a portfolio resource.
with days as (
    select opr_date from {{ ref('dim_date') }}
    where opr_date in (date '2025-11-02', date '2026-03-08')
),

ledger as (
    select l.opr_date, l.book, count(*) as n_lines
    from {{ ref('fct_settlement_hourly') }} l
    join days using (opr_date)
    group by l.opr_date, l.book
),

expected as (
    select h.opr_date, 'trading' as book,
           2 * count(*) filter (where b.position_mw <> 0) as n_expected
    from {{ ref('int_trading__cleared_bids') }} b
    join {{ ref('dim_hour') }} h on h.ts_utc = b.ts_utc
    join days using (opr_date)
    group by h.opr_date

    union all

    select h.opr_date, 'storage',
           2 * count(*) filter (where d.discharge_mw > 1e-9)
           + count(*) filter (where d.charge_mw > 1e-9)
    from {{ ref('stg_positions__battery_dispatch') }} d
    join {{ ref('dim_hour') }} h on h.ts_utc = d.ts_utc
    join days using (opr_date)
    group by h.opr_date

    union all

    select h.opr_date, 'supply', count(*) filter (where s.delivered_mw > 0)
    from {{ ref('int_supply__delivered_hourly') }} s
    join {{ ref('stg_resources__registry') }} r using (resource_id)
    join {{ ref('dim_hour') }} h on h.ts_utc = s.ts_utc
    join days using (opr_date)
    where r.origin = 'portfolio'
    group by h.opr_date
)

select e.opr_date, e.book, e.n_expected, coalesce(l.n_lines, 0) as n_lines
from expected e
left join ledger l using (opr_date, book)
where coalesce(l.n_lines, 0) <> e.n_expected
