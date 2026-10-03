{{ config(warn_if='>0', error_if='>3') }}
-- One outage report per calendar date. The fetcher never retries a day whose report was
-- absent, and three dates are missing on the profiled range (before 2026-08-26): held at that
-- ceiling, so a fourth one fails the build while the known three only warn. Newer dates are
-- covered by the warn-only companion test.
{% set profiled_end = "date '2026-08-26'" %}
with bounds as (
    select min(report_date) as first_date, least(max(report_date), {{ profiled_end }} - 1) as last_date
    from {{ ref('stg_caiso__outages_daily') }}
)

select d.opr_date as report_date
from {{ ref('dim_date') }} d
cross join bounds b
left join {{ ref('stg_caiso__outages_daily') }} o on o.report_date = d.opr_date
where d.opr_date between b.first_date and b.last_date
  and o.report_date is null
