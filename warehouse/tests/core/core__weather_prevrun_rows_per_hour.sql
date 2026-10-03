-- Every valid hour of the previous-runs archive holds one row per site and lead: eleven sites
-- times seven leads. A short hour would mean a cell dropped on the way through the unpivot.
with expected as (
    select count(*) * 7 as n_rows
    from {{ ref('weather_sites') }}
)

select
    w.ts_utc,
    count(*)   as n_rows,
    e.n_rows   as expected_rows
from {{ ref('stg_open_meteo__weather_prevrun') }} w
cross join expected e
group by w.ts_utc, e.n_rows
having count(*) <> e.n_rows
