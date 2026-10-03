-- The six asset parameters stamped on every dispatch control row equal the battery_assets
-- seed: what was simulated is what the warehouse says was simulated.
select
    c.asset_id,
    c.strategy_id,
    c.forecast_source,
    c.target_date
from {{ ref('stg_positions__battery_dispatch_control') }} c
left join {{ ref('battery_assets') }} a using (asset_id)
where a.asset_id is null
   or c.power_mw <> a.power_mw
   or c.energy_mwh <> a.energy_mwh
   or c.rte <> a.rte
   or c.cycles_per_day <> a.cycles_per_day
   or c.degradation_usd_mwh <> a.degradation_usd_mwh
   or c.soc0_frac <> a.soc0_frac
