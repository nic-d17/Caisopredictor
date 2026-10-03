-- Potential versus delivered generation per resource, supply strategy and priced hour: what the
-- ledger nets away. revenue_usd = delivered_mw * da_lmp_usd_mwh (hourly, so MW = MWh).
select
    d.resource_id,
    d.strategy_id,
    d.ts_utc,
    d.node,
    h.opr_date,
    h.hour_seq,
    h.he_pt,
    h.year,
    d.potential_mw,
    d.delivered_mw,
    d.curtailed_mw,
    d.da_lmp_usd_mwh,
    d.delivered_mw * d.da_lmp_usd_mwh as revenue_usd
from {{ ref('int_supply__delivered_hourly') }} d
join {{ ref('dim_hour') }} h using (ts_utc)
