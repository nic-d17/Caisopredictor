-- The hour-label tripwire: simulated solar correlates at least 0.95 with the SP15 fleet solar
-- forecast on every full portfolio year (about 0.98 with radiation stamped T placed at
-- ts_utc = T - 1 h, about 0.91 with the shift wrong). An error, because a wrong label
-- silently misprices every solar hour.
{{ config(tags=['portfolio_only']) }}
select
    v.resource_id,
    v.year,
    v.corr_with_fleet_forecast
from {{ ref('rpt_supply_shape_validation') }} v
join {{ ref('dim_resource') }} r using (resource_id)
where r.origin = 'portfolio'
  and v.technology = 'solar'
  and (v.corr_with_fleet_forecast is null or v.corr_with_fleet_forecast < 0.95)
