-- The landing step stamps ts_utc in pandas by row position inside the Pacific day; dim_hour
-- derives the same instant in DuckDB from (target_date, hour_seq). The two time-zone
-- implementations must agree on every landed row of the three tables.
with landed as (
    select 'issued' as source_table, file_name as block_key, target_date, hour_seq, ts_utc
    from {{ ref('stg_forecaster__issued_forecasts') }}
    union all
    select 'scored', score_table || '|' || model_gen, target_date, hour_seq, ts_utc
    from {{ ref('stg_forecaster__scored_forecasts') }}
    union all
    select 'replay', file_name, target_date, hour_seq, ts_utc
    from {{ ref('stg_forecaster__replay_forecasts') }}
)

select
    l.source_table,
    l.block_key,
    l.target_date,
    l.hour_seq,
    l.ts_utc   as landed_ts_utc,
    h.ts_utc   as dim_hour_ts_utc
from landed l
left join {{ ref('dim_hour') }} h
    on h.opr_date = l.target_date
   and h.hour_seq = l.hour_seq
where l.hour_seq is not null
  and (h.ts_utc is null or h.ts_utc <> l.ts_utc)
