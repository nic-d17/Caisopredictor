-- Forecast-vintage weather by valid hour, site and lead, with the site's role and the flag
-- that marks the k=1 issue vintage: the rows the forecaster actually sees when it issues one
-- day ahead. Its seam rule, reproduced here: a valid hour whose UTC date is its own Pacific
-- delivery date and whose UTC clock hour is at most 16 takes the run at lead 1 (initialised
-- before the issue); every later hour, including the Pacific evening hours whose UTC stamps
-- fall on the next day, takes the run at lead 2.
select
    w.ts_utc,
    w.site,
    w.lead_days,
    h.opr_date,
    h.hour_seq,
    s.site_role,
    w.temperature_c,
    w.relative_humidity_pct,
    w.shortwave_radiation_wm2,
    w.wind_speed_10m_ms,
    w.cloud_cover_pct,
    case
        when {{ utc_date('w.ts_utc') }} = h.opr_date and {{ utc_hour('w.ts_utc') }} <= 16
            then w.lead_days = 1
        else w.lead_days = 2
    end as is_k1_issue_vintage
from {{ ref('stg_open_meteo__weather_prevrun') }} w
join {{ ref('dim_hour') }} h using (ts_utc)
join {{ ref('dim_weather_site') }} s using (site)
