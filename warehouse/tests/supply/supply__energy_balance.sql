-- delivered + curtailed = potential in every settled hour, to 1e-9 MW.
select
    resource_id,
    strategy_id,
    ts_utc,
    potential_mw,
    delivered_mw,
    curtailed_mw
from {{ ref('int_supply__delivered_hourly') }}
where delivered_mw is null
   or curtailed_mw is null
   or abs(delivered_mw + curtailed_mw - potential_mw) > 1e-9
