-- The replay output of this build, one file per horizon; partial days are kept and flagged.
select
    file_name,
    horizon_days,
    node,
    target_date,
    row_in_day,
    hour_seq,
    ts_utc,
    he_pt,
    p10,
    p50,
    p90,
    p50_before,
    actual,
    naive_recent,
    naive_weekly,
    in_sample,
    n_rows_in_day,
    expected_hours,
    is_complete_day
from {{ source('forecaster', 'replay_forecasts') }}
