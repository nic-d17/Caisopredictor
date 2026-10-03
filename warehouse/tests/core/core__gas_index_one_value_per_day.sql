{{ config(severity='warn') }}
-- The gas index is a daily value carried on hourly rows: within a Pacific day it must not
-- move. Tested as a spread below 1e-9, not as one distinct value: a freshly fetched mean can
-- carry one ULP of float noise next to its neighbour (7.6850000000000005 beside 7.685).
select
    {{ operating_date('ts_utc') }} as opr_date,
    min(gas_index) as min_gas_index,
    max(gas_index) as max_gas_index
from {{ ref('stg_caiso__gas_index') }}
group by 1
having max(gas_index) - min(gas_index) >= 1e-9
