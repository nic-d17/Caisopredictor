-- At most one side of a strategy clears in any hour: supply clears above its offer, demand
-- below its bid, and every rule keeps the offer at or above the bid.
select strategy_id, forecast_source, ts_utc, count(*) as n_cleared
from {{ ref('int_trading__cleared_bids') }}
where cleared_mw > 0
group by strategy_id, forecast_source, ts_utc
having count(*) > 1
