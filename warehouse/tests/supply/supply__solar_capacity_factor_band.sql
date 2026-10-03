-- Planning band for single-axis-tracking PV at DC/AC 1.3 on a full portfolio year:
-- capacity factor in [0.29, 0.36] (NREL ATB 2024 one-axis class 1 mean is 0.340 at DC/AC 1.34;
-- Mojave 0.335 and Desert Center 0.327 on 2025 weather). Warn, not error: the band comes from
-- 2025 runs and a legitimately low-irradiance year must not paint every build red; a warning
-- is a finding to investigate, never a reason to widen the band. Mount and DC/AC ratio are
-- read from the registry's params_json: what was simulated, not what the seed says.
{{ config(severity='warn', tags=['portfolio_only']) }}
select
    y.resource_id,
    y.year,
    y.capacity_factor
from {{ ref('rpt_supply_resource_yearly') }} y
join {{ ref('dim_resource') }} r using (resource_id)
where y.origin = 'portfolio'
  and y.strategy_id = 'must_run'
  and y.is_full_year
  and y.technology = 'solar'
  and json_extract_string(r.params_json, '$.mount') = 'hsat'
  and cast(json_extract(r.params_json, '$.dc_ac_ratio') as double) = 1.3
  and (y.capacity_factor is null or y.capacity_factor < 0.29 or y.capacity_factor > 0.36)
