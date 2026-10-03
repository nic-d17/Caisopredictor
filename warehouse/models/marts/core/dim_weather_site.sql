-- The eleven Open-Meteo sites the forecaster reads, from the seed: five load cities whose
-- temperatures are blended with these weights, three wind areas and three solar regions.
select
    site,
    role as site_role,
    latitude,
    longitude,
    load_weight
from {{ ref('weather_sites') }}
