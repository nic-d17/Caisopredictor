-- One row per UTC hour (interval start). The only place Pacific calendar attributes are
-- derived: facts join on ts_utc and never recompute operating date or hour labels.
with spine as (
    select unnest(generate_series(
        timestamptz '{{ var("calendar_start_utc") }}',
        timestamptz '{{ var("calendar_end_utc") }}',
        interval 1 hour)) as ts_utc
),

localized as (
    select
        ts_utc,
        {{ to_market_time('ts_utc') }}    as ts_pt,
        {{ operating_date('ts_utc') }}    as opr_date,
        {{ hour_ending_clock('ts_utc') }} as he_clock,
        {{ hour_seq('ts_utc') }}          as hour_seq
    from spine
),

flagged as (
    select
        *,
        cast(date_diff('minute', ts_utc at time zone 'UTC', ts_pt) / 60 as integer) as utc_offset_hours,
        cast(count(*) over (partition by opr_date) as integer)                      as hours_in_day
    from localized
)

select
    ts_utc,
    ts_pt,
    opr_date,
    cast(hour_seq as integer) as hour_seq,
    cast(he_clock as integer) as he_pt,
    -- OASIS OPR_HR: the repeated 01:00 hour of the fall-back day is hour ending 25.
    cast(case when hours_in_day = 25 and he_clock = 2 and hour_seq = 3 then 25 else he_clock end as integer) as he_caiso,
    utc_offset_hours,
    utc_offset_hours = -7 as is_dst,
    hours_in_day,
    hours_in_day <> 24 as is_dst_transition_day,
    -- The estimator's on-peak mask (HE 7-22 every day), not the WECC Mon-Sat definition.
    he_clock between 7 and 22 as is_onpeak_he7_22,
    -- The estimator's HOUR_BLOCK partition, used by its walk-forward band.
    case when he_clock <= 7 then 'night'
         when he_clock <= 16 then 'solar'
         when he_clock <= 21 then 'ramp'
         else 'eve' end as hour_block,
    cast(isodow(opr_date) as integer) as day_of_week_iso,
    cast(month(opr_date) as integer)  as month_of_year,
    cast(year(opr_date) as integer)   as year
from flagged
