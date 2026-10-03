select
    '{{ var("node") }}' as node,
    ts_utc,
    lmp as lmp_usd_mwh,
    mcc as mcc_usd_mwh
from {{ source('caiso', 'dam_lmp') }}
