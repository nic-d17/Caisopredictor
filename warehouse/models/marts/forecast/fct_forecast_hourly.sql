-- Every forecast row the warehouse evaluates or trades on, from two sources: `live`, the
-- position-eligible issues of the production record (live, complete, one day ahead), and
-- `replay`, the offline reconstruction at horizons 1..7. Calendar labels come from dim_hour
-- through ts_utc; rows the landing step could not stamp are left out.
with live as (
    select
        'live'              as forecast_source,
        i.horizon_days,
        f.node,
        f.ts_utc,
        f.p10,
        f.p50,
        f.p90,
        cast(null as double) as p50_before,
        i.issued_at_utc,
        f.model_gen,
        false               as in_sample,
        i.is_complete       as is_complete_day
    from {{ ref('stg_forecaster__issued_forecasts') }} f
    join {{ ref('int_forecasts__issues') }} i using (file_name)
    where i.is_position_eligible
      and f.ts_utc is not null
),

replay as (
    select
        'replay'            as forecast_source,
        horizon_days,
        node,
        ts_utc,
        p10,
        p50,
        p90,
        p50_before,
        cast(null as timestamptz) as issued_at_utc,
        cast(null as varchar)     as model_gen,
        in_sample,
        is_complete_day
    from {{ ref('stg_forecaster__replay_forecasts') }}
    where ts_utc is not null
),

unioned as (
    select * from live
    union all
    select * from replay
)

select
    u.forecast_source,
    u.horizon_days,
    u.node,
    u.ts_utc,
    h.opr_date,
    h.hour_seq,
    h.he_pt,
    u.p10,
    u.p50,
    u.p90,
    u.p50_before,
    u.issued_at_utc,
    u.model_gen,
    u.in_sample,
    u.is_complete_day,
    not u.in_sample and u.is_complete_day as is_skill_eligible
from unioned u
join {{ ref('dim_hour') }} h using (ts_utc)
