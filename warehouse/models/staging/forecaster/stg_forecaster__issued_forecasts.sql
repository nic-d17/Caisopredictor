-- One row per line of every issued forecast file. Types and the UTC key come from the landing
-- step; this view only fixes the column set the warehouse reads.
select
    file_name,
    node,
    target_date,
    is_reissue_file,
    row_in_file,
    hour_seq,
    ts_utc,
    interval_start_pt,
    he_pt,
    p10,
    p50,
    p90,
    issued_at_utc,
    model_gen,
    n_rows_in_file,
    expected_hours
from {{ source('forecaster', 'issued_forecasts') }}
