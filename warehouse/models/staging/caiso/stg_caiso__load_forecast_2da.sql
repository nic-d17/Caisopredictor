select
    ts_utc,
    load_fc as load_forecast_mw
from {{ source('caiso', 'load_forecast_2da') }}
