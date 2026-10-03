select
    ts_utc,
    gas as gas_index
from {{ source('caiso', 'gas_index') }}
