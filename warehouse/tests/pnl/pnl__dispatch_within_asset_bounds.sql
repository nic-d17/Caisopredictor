-- Every dispatched hour respects the asset: 0 <= charge, discharge <= power_mw and
-- 0 <= soc <= energy_mwh (tolerance 1e-5, the LP's own feasibility tolerance).
select d.asset_id, d.strategy_id, d.forecast_source, d.ts_utc, d.charge_mw, d.discharge_mw, d.soc_mwh
from {{ ref('stg_positions__battery_dispatch') }} d
join {{ ref('battery_assets') }} a using (asset_id)
where d.charge_mw < -1e-5 or d.charge_mw > a.power_mw + 1e-5
   or d.discharge_mw < -1e-5 or d.discharge_mw > a.power_mw + 1e-5
   or d.soc_mwh < -1e-5 or d.soc_mwh > a.energy_mwh + 1e-5
