{{ config(severity='warn') }}
-- Missing outage reports from 2026-08-26 on: warn only (see the profiled companion test).
{% set profiled_end = "date '2026-08-26'" %}
with bounds as (
    select greatest(min(report_date), {{ profiled_end }}) as first_date, max(report_date) as last_date
    from {{ ref('stg_caiso__outages_daily') }}
)

select d.opr_date as report_date
from {{ ref('dim_date') }} d
cross join bounds b
left join {{ ref('stg_caiso__outages_daily') }} o on o.report_date = d.opr_date
where d.opr_date between b.first_date and b.last_date
  and o.report_date is null
