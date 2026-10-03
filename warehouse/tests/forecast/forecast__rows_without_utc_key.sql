{{ config(severity='warn') }}
-- Rows the position rule could not stamp (a partial block on a 25-hour day): they are landed,
-- excluded from every mart, and counted here so that they do not go unnoticed.
select 'issued' as source_table, file_name as block_key, target_date, he_pt
from {{ ref('stg_forecaster__issued_forecasts') }}
where ts_utc is null
union all
select 'scored', score_table || '|' || model_gen, target_date, he_pt
from {{ ref('stg_forecaster__scored_forecasts') }}
where ts_utc is null
union all
select 'replay', file_name, target_date, he_pt
from {{ ref('stg_forecaster__replay_forecasts') }}
where ts_utc is null
