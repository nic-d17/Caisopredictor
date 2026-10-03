-- Every forecast row next to what happened: the day-ahead price of the hour, the signed and
-- absolute error, the band hit, and the two persistence baselines. Rows whose hour has no
-- day-ahead price yet (the newest live issue every morning) carry null actuals and are not
-- skill-eligible here, whatever the hourly mart said.
select
    f.forecast_source,
    f.horizon_days,
    f.node,
    f.ts_utc,
    f.opr_date,
    f.hour_seq,
    f.he_pt,
    f.p10,
    f.p50,
    f.p90,
    p.lmp_usd_mwh                                   as actual_usd_mwh,
    f.p50 - p.lmp_usd_mwh                           as error_usd_mwh,
    abs(f.p50 - p.lmp_usd_mwh)                      as abs_error_usd_mwh,
    p.lmp_usd_mwh between f.p10 and f.p90           as in_band,
    b.naive_recent_usd_mwh,
    b.naive_weekly_usd_mwh,
    f.issued_at_utc,
    f.model_gen,
    f.in_sample,
    f.is_complete_day,
    f.is_skill_eligible and p.lmp_usd_mwh is not null as is_skill_eligible
from {{ ref('fct_forecast_hourly') }} f
left join {{ ref('fct_dam_prices_hourly') }} p
    on p.node = f.node
   and p.ts_utc = f.ts_utc
left join {{ ref('int_forecasts__naive_baselines') }} b
    on b.node = f.node
   and b.ts_utc = f.ts_utc
   and b.horizon_days = f.horizon_days
