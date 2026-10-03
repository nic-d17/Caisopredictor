-- 0 <= potential_mw <= ac_mw in every simulated hour (the inverter clips at the AC rating; the
-- wind chain is bounded by the power curve times (1 - losses)).
select
    g.resource_id,
    g.ts_utc,
    g.potential_mw,
    r.ac_mw
from {{ ref('stg_resources__generation') }} g
join {{ ref('stg_resources__registry') }} r using (resource_id)
where g.potential_mw is null
   or g.potential_mw < 0
   or g.potential_mw > r.ac_mw
