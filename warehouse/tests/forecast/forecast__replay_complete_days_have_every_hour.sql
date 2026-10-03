-- A replay day flagged complete holds exactly hours_in_day rows (23, 24 or 25), each on its own
-- instant, so the flag the skill marts rely on means what it says.
with per_day as (
    select
        horizon_days,
        target_date,
        count(*)                as n_rows,
        count(distinct ts_utc)  as n_instants,
        bool_and(is_complete_day) as is_complete_day
    from {{ ref('stg_forecaster__replay_forecasts') }}
    group by horizon_days, target_date
)

select
    p.horizon_days,
    p.target_date,
    p.n_rows,
    p.n_instants,
    d.hours_in_day
from per_day p
join {{ ref('dim_date') }} d on d.opr_date = p.target_date
where p.is_complete_day
  and (p.n_rows <> d.hours_in_day or p.n_instants <> d.hours_in_day)
