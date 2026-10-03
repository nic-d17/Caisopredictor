-- One row per asset, strategy, forecast source and dispatched day, idle days included: the
-- Python-side control totals the storage ledger is reconciled against.
select
    asset_id,
    strategy_id,
    forecast_source,
    target_date,
    n_hours,
    charge_mwh,
    discharge_mwh,
    settle_usd,
    power_mw,
    energy_mwh,
    rte,
    cycles_per_day,
    degradation_usd_mwh,
    soc0_frac
from {{ source('positions', 'battery_dispatch_control') }}
