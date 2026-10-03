-- Day-ahead and real-time price per node and UTC hour. Every DA hour appears; where no FMM
-- price exists the hour carries n_fmm_intervals = 0 and rt_price_status = 'missing', never a
-- zero. dart_usd_mwh is the day-ahead price minus the hourly FMM mean: what a 1 MW virtual
-- supply award earns per hour (before fees), null until four intervals exist.
select
    da.node,
    da.ts_utc,
    da.opr_date,
    da.hour_seq,
    da.he_pt,
    da.lmp_usd_mwh                               as da_lmp_usd_mwh,
    da.mcc_usd_mwh                               as da_mcc_usd_mwh,
    rt.rt_fmm_lmp_usd_mwh,
    cast(coalesce(rt.n_intervals, 0) as integer) as n_fmm_intervals,
    da.lmp_usd_mwh - rt.rt_fmm_lmp_usd_mwh       as dart_usd_mwh,
    coalesce(rt.rt_price_status, 'missing')      as rt_price_status
from {{ ref('fct_dam_prices_hourly') }} da
left join {{ ref('int_prices__fmm_hourly') }} rt
  on rt.node = da.node
 and rt.ts_utc = da.ts_utc
