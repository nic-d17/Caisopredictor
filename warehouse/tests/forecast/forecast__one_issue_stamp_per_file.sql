-- The forecaster writes one issue instant and one generation tag per file, repeated on every
-- row; a file with two of either was not written by it.
select
    file_name,
    count(distinct issued_at_utc) as n_stamps,
    count(distinct model_gen)     as n_tags
from {{ ref('stg_forecaster__issued_forecasts') }}
group by file_name
having count(distinct issued_at_utc) > 1 or count(distinct model_gen) > 1
