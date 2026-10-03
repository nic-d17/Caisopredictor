{{ config(severity='warn') }}
-- Missing GHG allowance days from 2026-08-26 on: warn only (see the profiled companion test).
{% set profiled_end = "date '2026-08-26'" %}
with bounds as (
    select greatest(min(opr_date), {{ profiled_end }}) as first_date, max(opr_date) as last_date
    from {{ ref('stg_caiso__ghg_allowance') }}
)

select d.opr_date
from {{ ref('dim_date') }} d
cross join bounds b
left join {{ ref('stg_caiso__ghg_allowance') }} g using (opr_date)
where d.opr_date between b.first_date and b.last_date
  and g.opr_date is null
