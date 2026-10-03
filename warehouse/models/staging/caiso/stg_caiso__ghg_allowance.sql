-- One row per Pacific day, stamped at Pacific midnight (07:00 or 08:00 UTC): key on the date.
select
    {{ operating_date('ts_utc') }} as opr_date,
    ts_utc,
    ghg as ghg_index
from {{ source('caiso', 'ghg_allowance') }}
