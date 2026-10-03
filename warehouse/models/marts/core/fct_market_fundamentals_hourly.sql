-- The market fundamentals of every priced hour, as published for that hour or that day: the
-- spine is the set of day-ahead price hours. These are the published series, not the
-- forecaster's features: the forecaster lags gas and GHG by one Pacific day and reads the
-- outage report of the day before delivery; here gas, GHG and the outage report are those of
-- the operating date itself. The temperature is the one feature taken as the forecaster sees
-- it: the k=1 issue vintage of the five load cities, blended by the seed's load weights, so
-- that the weather mart feeds this one.
with spine as (
    select distinct ts_utc, opr_date, hour_seq
    from {{ ref('fct_dam_prices_hourly') }}
),

load_cities as (
    select count(*) as n_cities
    from {{ ref('dim_weather_site') }}
    where site_role = 'load_city'
),

temperature as (
    select
        w.ts_utc,
        case
            when count(w.temperature_c) = any_value(c.n_cities)
                then sum(w.temperature_c * s.load_weight) / sum(s.load_weight)
        end as load_weighted_temperature_c
    from {{ ref('fct_weather_forecast_hourly') }} w
    join {{ ref('dim_weather_site') }} s using (site)
    cross join load_cities c
    where w.is_k1_issue_vintage
      and w.site_role = 'load_city'
    group by w.ts_utc
)

select
    sp.ts_utc,
    sp.opr_date,
    sp.hour_seq,
    l.load_forecast_mw,
    r.solar_forecast_mw,
    r.wind_forecast_mw,
    l.load_forecast_mw - r.solar_forecast_mw - r.wind_forecast_mw as net_load_forecast_mw,
    g.gas_index,
    ghg.ghg_index,
    o.outage_mw,
    o.outage_forced_mw,
    t.load_weighted_temperature_c
from spine sp
left join {{ ref('stg_caiso__load_forecast_2da') }} l using (ts_utc)
left join {{ ref('stg_caiso__renewable_forecast_dam') }} r using (ts_utc)
left join {{ ref('stg_caiso__gas_index') }} g using (ts_utc)
left join {{ ref('stg_caiso__ghg_allowance') }} ghg using (opr_date)
left join {{ ref('stg_caiso__outages_daily') }} o on o.report_date = sp.opr_date
left join temperature t using (ts_utc)
