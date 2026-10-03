-- One row per simulated resource, portfolio and ad hoc alike: the registry as a dimension.
select
    resource_id,
    origin,
    technology,
    site,
    node,
    latitude,
    longitude,
    grid_latitude,
    grid_longitude,
    grid_elevation_m,
    ac_mw,
    params_json,
    weather_endpoint,
    weather_model,
    period_start_utc,
    period_end_utc,
    sim_version
from {{ ref('stg_resources__registry') }}
