-- The GHG allowance index is one row per Pacific day. On the profiled range (before
-- 2026-08-26) no day is missing, so a missing day there is an error; newer rows are covered
-- by the warn-only companion test, because a gap in a fresh fetch is an upstream event, not a
-- broken build.
{% set profiled_end = "date '2026-08-26'" %}
with bounds as (
    select min(opr_date) as first_date, least(max(opr_date), {{ profiled_end }} - 1) as last_date
    from {{ ref('stg_caiso__ghg_allowance') }}
)

select d.opr_date
from {{ ref('dim_date') }} d
cross join bounds b
left join {{ ref('stg_caiso__ghg_allowance') }} g using (opr_date)
where d.opr_date between b.first_date and b.last_date
  and g.opr_date is null
