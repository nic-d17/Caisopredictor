-- Interior containment for the renewable forecast: the same rule as the load forecast (every
-- priced hour up to the end of the shorter cache has a row; rows past the price end are
-- expected after a morning issue and untested).
with bound as (
    select least(
        (select max(ts_utc) from {{ ref('stg_caiso__dam_lmp') }}),
        (select max(ts_utc) from {{ ref('stg_caiso__renewable_forecast_dam') }})
    ) as last_common_ts_utc
)

select p.ts_utc
from {{ ref('stg_caiso__dam_lmp') }} p
cross join bound b
left join {{ ref('stg_caiso__renewable_forecast_dam') }} r using (ts_utc)
where p.ts_utc <= b.last_common_ts_utc
  and r.ts_utc is null
