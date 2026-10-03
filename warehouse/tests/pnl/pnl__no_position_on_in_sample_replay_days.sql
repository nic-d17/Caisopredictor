-- No replay position traces to an in-sample day, a partial day or a horizon other than 1:
-- the replay k=1 rows of every replay bid day and replay dispatch day are out of sample and
-- complete.
with replay_days as (
    select target_date,
           bool_or(in_sample)                               as any_in_sample,
           bool_and(is_complete_day)                        as complete
    from {{ ref('stg_forecaster__replay_forecasts') }}
    where horizon_days = 1
    group by target_date
),

positions as (
    select target_date from {{ ref('stg_positions__virtual_bids') }} where forecast_source = 'replay'
    union
    select target_date from {{ ref('stg_positions__battery_dispatch_control') }} where forecast_source = 'replay'
)

select p.target_date, r.any_in_sample, r.complete
from positions p
left join replay_days r using (target_date)
where r.target_date is null
   or r.any_in_sample
   or not r.complete
