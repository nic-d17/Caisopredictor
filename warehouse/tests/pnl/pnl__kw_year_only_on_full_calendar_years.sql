-- usd_per_kw_year is null on every window that is not a full calendar year with at least 98%
-- of its days settled, and equals usd_per_mw_day * 365 / 1000 where it is published.
select
    s.asset_id, s.strategy_id, s.window_id, s.n_days, s.n_days_in_window,
    w.is_full_calendar_year, s.usd_per_mw_day, s.usd_per_kw_year
from {{ ref('rpt_storage_strategy_summary') }} s
join (select distinct window_id, is_full_calendar_year from {{ ref('dim_window_day') }}) w
  using (window_id)
where (not (w.is_full_calendar_year and s.n_days >= 0.98 * s.n_days_in_window)
       and s.usd_per_kw_year is not null)
   or (w.is_full_calendar_year and s.n_days >= 0.98 * s.n_days_in_window
       and abs(s.usd_per_kw_year - s.usd_per_mw_day * 365.0 / 1000.0) > 1e-9)
