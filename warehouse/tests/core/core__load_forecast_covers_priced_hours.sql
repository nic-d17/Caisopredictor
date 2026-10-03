-- Interior containment: every priced hour up to the end of whichever cache ends first has a
-- load-forecast row. Rows beyond the price end are expected and untested: after every morning
-- issue the load cache runs 41 hours past the price cache, and the two share one key set only
-- after a late scoring-only run. A hole inside the common range is an error, because every
-- fundamentals row and every forecast feature on that hour would be wrong.
with bound as (
    select least(
        (select max(ts_utc) from {{ ref('stg_caiso__dam_lmp') }}),
        (select max(ts_utc) from {{ ref('stg_caiso__load_forecast_2da') }})
    ) as last_common_ts_utc
)

select p.ts_utc
from {{ ref('stg_caiso__dam_lmp') }} p
cross join bound b
left join {{ ref('stg_caiso__load_forecast_2da') }} l using (ts_utc)
where p.ts_utc <= b.last_common_ts_utc
  and l.ts_utc is null
