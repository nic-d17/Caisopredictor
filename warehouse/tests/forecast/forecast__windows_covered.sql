-- Every evaluation window must be closed on every state the production loop leaves the data
-- in: its end_date is on or before the last complete day-ahead day AND before the target date
-- of the newest issued forecast. Right after the morning issue for day D the prices of D are
-- not published, so a window reaching D would be closed on an evening snapshot and open on a
-- morning one, and its numbers would move between the two. This is the guard that refuses a
-- window added open.
with priced_days as (
    select opr_date, count(*) as n_rows
    from {{ ref('fct_dam_prices_hourly') }}
    group by opr_date
),

last_complete_day as (
    select max(p.opr_date) as opr_date
    from priced_days p
    join {{ ref('dim_date') }} d using (opr_date)
    where p.n_rows = d.hours_in_day
),

newest_issue as (
    select max(target_date) as target_date
    from {{ ref('stg_forecaster__issued_forecasts') }}
    where not is_reissue_file
)

select
    w.window_id,
    w.end_date,
    l.opr_date    as last_complete_dam_day,
    n.target_date as newest_issue_day
from {{ ref('evaluation_windows') }} w
cross join last_complete_day l
cross join newest_issue n
where w.end_date > l.opr_date
   or w.end_date >= n.target_date
   or l.opr_date is null
   or n.target_date is null
