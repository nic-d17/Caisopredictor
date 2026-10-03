-- The shape value factor of a portfolio resource lies in [0, 1.5] on every full year. Full
-- years only: must-run solar over March-May alone has a value factor of -1.42 on correct data,
-- so an ad hoc spring window must not fail its own build (portfolio_only, excluded there).
{{ config(tags=['portfolio_only']) }}
select
    resource_id,
    strategy_id,
    year,
    value_factor
from {{ ref('rpt_supply_resource_yearly') }}
where origin = 'portfolio'
  and is_full_year
  and (value_factor is null or value_factor < 0 or value_factor > 1.5)
