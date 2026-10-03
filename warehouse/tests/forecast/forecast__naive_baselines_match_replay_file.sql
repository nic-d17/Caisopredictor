-- The SQL persistence baselines reproduce the forecaster's `naive` and `naive_weekly` columns
-- on every replay row. The file rounds to 2 dp, so the tolerance is half a cent, plus a
-- floating-point margin for the one price that sits on a rounding tie (24.095). A null on
-- one side must be a null on the other (the hour after spring-forward has no counterpart on
-- the previous day).
{% set tolerance = '0.005 + 1e-9' %}
select
    r.horizon_days,
    r.ts_utc,
    r.naive_recent,
    b.naive_recent_usd_mwh,
    r.naive_weekly,
    b.naive_weekly_usd_mwh
from {{ ref('stg_forecaster__replay_forecasts') }} r
left join {{ ref('int_forecasts__naive_baselines') }} b
    on b.node = r.node
   and b.ts_utc = r.ts_utc
   and b.horizon_days = r.horizon_days
where r.ts_utc is not null
  and (
        (r.naive_recent is null) <> (b.naive_recent_usd_mwh is null)
     or abs(r.naive_recent - b.naive_recent_usd_mwh) > {{ tolerance }}
     or (r.naive_weekly is null) <> (b.naive_weekly_usd_mwh is null)
     or abs(r.naive_weekly - b.naive_weekly_usd_mwh) > {{ tolerance }}
  )
