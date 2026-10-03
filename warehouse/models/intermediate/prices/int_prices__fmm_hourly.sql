-- The hourly real-time price a virtual award liquidates at: the simple mean of the four FMM
-- intervals of the hour (tariff section 11.3), from the incremental price store. An hour with
-- fewer than four intervals has no price and is `missing`, never zero; an hour with any
-- provisional interval is provisional. Hours roll up with hour_start_utc (never date_trunc on
-- a TIMESTAMPTZ: that would depend on the session time zone).
select
    node,
    ts_utc_hour as ts_utc,
    cast(count(*) as integer) as n_intervals,
    case when count(*) = 4 then avg(lmp_usd_mwh) end as rt_fmm_lmp_usd_mwh,
    case
        when count(*) < 4 then 'missing'
        when bool_or(price_status = 'provisional') then 'provisional'
        else 'final'
    end as rt_price_status
from {{ ref('fct_fmm_prices_15min') }}
group by node, ts_utc_hour
