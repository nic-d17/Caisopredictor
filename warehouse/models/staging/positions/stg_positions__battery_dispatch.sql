-- One row per asset, strategy, forecast source and hour of committed battery dispatch, idle
-- hours included.
select
    asset_id,
    strategy_id,
    forecast_source,
    node,
    target_date,
    ts_utc,
    hour_seq,
    decision_price_usd_mwh,
    charge_mw,
    discharge_mw,
    soc_mwh
from {{ source('positions', 'battery_dispatch') }}
