-- dart_usd_mwh is the day-ahead price minus the hourly real-time price wherever both exist,
-- and null wherever the real-time price is.
select node, ts_utc, da_lmp_usd_mwh, rt_fmm_lmp_usd_mwh, dart_usd_mwh
from {{ ref('fct_prices_hourly') }}
where (rt_fmm_lmp_usd_mwh is not null and abs(dart_usd_mwh - (da_lmp_usd_mwh - rt_fmm_lmp_usd_mwh)) > 1e-9)
   or (rt_fmm_lmp_usd_mwh is null and dart_usd_mwh is not null)
