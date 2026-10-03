-- The storage book's hourly fact: the committed schedule with its state of charge, which the
-- ledger does not carry, next to the day-ahead price it settles at (null until published).
select
    d.asset_id,
    d.strategy_id,
    d.forecast_source,
    d.node,
    d.ts_utc,
    h.opr_date,
    h.hour_seq,
    h.he_pt,
    d.decision_price_usd_mwh,
    d.charge_mw,
    d.discharge_mw,
    d.soc_mwh,
    p.lmp_usd_mwh as da_lmp_usd_mwh
from {{ ref('stg_positions__battery_dispatch') }} d
join {{ ref('dim_hour') }} h on h.ts_utc = d.ts_utc
left join {{ ref('fct_dam_prices_hourly') }} p
  on p.node = d.node
 and p.ts_utc = d.ts_utc
