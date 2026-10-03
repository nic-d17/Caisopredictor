-- Planning band for an 80 m generic turbine fleet at the SP15 passes on a full portfolio year:
-- capacity factor in [0.30, 0.45] (Tehachapi about 0.39 and San Gorgonio about 0.36 on 2025
-- HRRR weather with the 11.5 m/s rated speed, density correction and 15% losses). Warn, not
-- error: a legitimately low-wind year must not paint every build red, and the band is never
-- widened after seeing a result.
{{ config(severity='warn', tags=['portfolio_only']) }}
select
    resource_id,
    year,
    capacity_factor
from {{ ref('rpt_supply_resource_yearly') }}
where origin = 'portfolio'
  and strategy_id = 'must_run'
  and is_full_year
  and technology = 'wind'
  and (capacity_factor is null or capacity_factor < 0.30 or capacity_factor > 0.45)
