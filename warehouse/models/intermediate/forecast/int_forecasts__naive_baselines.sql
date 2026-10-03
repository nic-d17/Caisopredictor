-- The two persistence baselines the forecaster reports against, for every priced hour and every
-- horizon 1..7: the price of the same Pacific clock hour on the issue day (target minus horizon)
-- and on the same weekday a week earlier.
--
-- This is the one deliberate exception to "never key on (opr_date, he_pt)": the forecaster
-- looks a baseline up by Pacific date and clock hour, and on the fall-back day, where clock
-- hour 1 happens twice, its dictionary keeps the later instant. The lookup below reproduces
-- that rule with arg_max over ts_utc; a parity test holds it to the replay file's columns.
-- Where the looked-up hour does not exist (the hour after spring-forward) the baseline is null.
with prices as (
    select node, ts_utc, opr_date, he_pt
    from {{ ref('fct_dam_prices_hourly') }}
),

lookup as (
    select
        node,
        opr_date,
        he_pt,
        arg_max(lmp_usd_mwh, ts_utc) as lmp_usd_mwh
    from {{ ref('fct_dam_prices_hourly') }}
    group by node, opr_date, he_pt
),

horizons as (
    select unnest([1, 2, 3, 4, 5, 6, 7]) as horizon_days
)

select
    p.node,
    p.ts_utc,
    cast(h.horizon_days as integer) as horizon_days,
    recent.lmp_usd_mwh as naive_recent_usd_mwh,
    weekly.lmp_usd_mwh as naive_weekly_usd_mwh
from prices p
cross join horizons h
left join lookup recent
    on recent.node = p.node
   and recent.opr_date = p.opr_date - h.horizon_days
   and recent.he_pt = p.he_pt
left join lookup weekly
    on weekly.node = p.node
   and weekly.opr_date = p.opr_date - 7
   and weekly.he_pt = p.he_pt
