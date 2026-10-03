{# Interior Pacific operating dates must hold hours_in_day * intervals_per_hour rows per group.
   The expected set is the calendar (dim_date between each group's first and last date), not the
   dates that happen to have rows: a date with no rows at all is a failure, not an absence.
   The first and last date of each group are partial by construction (requests end at UTC
   midnight) and are skipped. Never compare with 24: DST days have 23 or 25 hours. #}
{% test complete_operating_days(model, ts_column='ts_utc', intervals_per_hour=1, group_by=[]) %}
with counted as (
    select
        {% for col in group_by %}m.{{ col }},{% endfor %}
        h.opr_date,
        count(*) as n_rows
    from {{ model }} m
    join {{ ref('dim_hour') }} h on h.ts_utc = {{ hour_start_utc('m.' ~ ts_column) }}
    group by all
),
bounds as (
    select
        {% for col in group_by %}{{ col }},{% endfor %}
        min(opr_date) as first_date,
        max(opr_date) as last_date
    from counted
    group by all
),
expected as (
    select
        {% for col in group_by %}b.{{ col }},{% endfor %}
        d.opr_date,
        d.hours_in_day * {{ intervals_per_hour }} as expected_rows
    from bounds b
    join {{ ref('dim_date') }} d
      on d.opr_date > b.first_date
     and d.opr_date < b.last_date
)
select
    e.*,
    coalesce(c.n_rows, 0) as n_rows
from expected e
left join counted c
  on c.opr_date = e.opr_date
  {% for col in group_by %} and c.{{ col }} = e.{{ col }}{% endfor %}
where coalesce(c.n_rows, 0) <> e.expected_rows
{% endtest %}
