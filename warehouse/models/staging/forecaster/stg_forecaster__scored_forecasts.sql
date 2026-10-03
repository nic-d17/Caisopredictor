-- Scored rows from scorecard.csv and reissues.csv, one block per (date, node, model_gen).
select
    score_table,
    target_date,
    node,
    model_gen,
    row_in_day,
    hour_seq,
    ts_utc,
    he_pt,
    p10,
    p50,
    p90,
    actual
from {{ source('forecaster', 'scored_forecasts') }}
