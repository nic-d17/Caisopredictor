{{ config(materialized='table') }}
-- The 386-column previous-runs file in long form: one row per valid hour, site and lead, with
-- the five variables as columns. A table, not a view: the file is 36 MB and a view would
-- re-parse it on every read.
--
-- Every value column is cast to double first because the sniffer types integer-looking
-- columns as BIGINT; UNPIVOT INCLUDE NULLS keeps the cells that are null in the file (the
-- default drops them, and the count of 77 rows per hour would silently fail). The column
-- names are parsed once, over the single row the LIMIT returns, and joined back, rather than
-- running three regular expressions on every one of the 8.7 million long rows.
with typed as (
    select
        ts_utc,
        cast(columns(* exclude (ts_utc)) as double)
    from {{ source('open_meteo', 'weather_prevrun') }}
),

long as (
    select ts_utc, col, value
    from typed
    unpivot include nulls (value for col in (columns(* exclude (ts_utc))))
),

names as (
    select
        col,
        regexp_extract(col, '^(.+)_previous_day([1-7])__(.+)$', 1)                  as variable,
        cast(regexp_extract(col, '^(.+)_previous_day([1-7])__(.+)$', 2) as integer) as lead_days,
        regexp_extract(col, '^(.+)_previous_day([1-7])__(.+)$', 3)                  as site
    from (
        select col
        from (select * from typed limit 1)
        unpivot include nulls (value for col in (columns(* exclude (ts_utc))))
    )
)

select
    l.ts_utc,
    n.site,
    n.lead_days,
    max(l.value) filter (where n.variable = 'temperature_2m')       as temperature_c,
    max(l.value) filter (where n.variable = 'relative_humidity_2m') as relative_humidity_pct,
    max(l.value) filter (where n.variable = 'shortwave_radiation')  as shortwave_radiation_wm2,
    max(l.value) filter (where n.variable = 'wind_speed_10m')       as wind_speed_10m_ms,
    max(l.value) filter (where n.variable = 'cloud_cover')          as cloud_cover_pct
from long l
join names n using (col)
group by l.ts_utc, n.site, n.lead_days
