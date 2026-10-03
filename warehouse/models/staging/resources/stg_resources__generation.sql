-- Simulated potential output, one row per resource and hour beginning, as landed. Hours beyond
-- the day-ahead price history stay here and are never settled.
select
    resource_id,
    ts_utc,
    potential_mw
from {{ source('resources', 'resource_generation') }}
