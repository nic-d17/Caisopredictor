select
    ts_utc,
    solar_fc as solar_forecast_mw,
    wind_fc  as wind_forecast_mw
from {{ source('caiso', 'renewable_forecast_dam') }}
