-- One row per Pacific operating date. hours_in_day is 23, 24 or 25.
select
    opr_date,
    any_value(hours_in_day)          as hours_in_day,
    any_value(is_dst_transition_day) as is_dst_transition_day,
    any_value(day_of_week_iso)       as day_of_week_iso,
    any_value(day_of_week_iso) >= 6  as is_weekend,
    cast(date_trunc('month', opr_date) as date) as month_start,
    any_value(year)                  as year,
    min(ts_utc)                      as first_ts_utc,
    max(ts_utc)                      as last_ts_utc,
    {{ bid_deadline_utc('opr_date') }} as bid_deadline_utc
from {{ ref('dim_hour') }}
group by opr_date
