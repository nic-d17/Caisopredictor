select
    p.node,
    p.ts_utc,
    h.opr_date,
    h.hour_seq,
    h.he_pt,
    p.lmp_usd_mwh,
    p.mcc_usd_mwh
from {{ ref('stg_caiso__dam_lmp') }} p
join {{ ref('dim_hour') }} h using (ts_utc)
