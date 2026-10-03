-- One row per virtual bid, as landed. Types and the UTC key come from the fact step; this view
-- fixes the column set the warehouse reads. No price of the delivery day is visible here.
select
    strategy_id,
    forecast_source,
    node,
    target_date,
    ts_utc,
    side,
    bid_mw,
    limit_price_usd_mwh,
    info_cutoff_utc,
    forecast_issued_at_utc,
    info_max_da_ts_utc
from {{ source('positions', 'virtual_bids') }}
