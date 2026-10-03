-- Fifteen-minute market prices as the files hold them, one row per node and interval start.
select
    '{{ var("node") }}' as node,
    ts_utc              as interval_start_utc,
    lmp                 as lmp_usd_mwh,
    mce                 as mce_usd_mwh,
    mcc                 as mcc_usd_mwh,
    mcl                 as mcl_usd_mwh,
    mghg                as mghg_usd_mwh,
    fetched_at_utc
from {{ source('caiso_rt', 'fmm_lmp') }}
