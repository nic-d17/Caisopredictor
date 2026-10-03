-- On replay and live windows every strategy of a book is reported on exactly the days of the
-- book-of-record strategy of that source: n_days, first and last day equal across the rows
-- a reader compares, so a baseline is never shown on its own longer history.
with trading as (
    select window_id, strategy_id, forecast_source, n_days, first_settled_date, last_settled_date
    from {{ ref('rpt_trading_strategy_summary') }}
    where fee_scenario_id = 'gross'
),

storage as (
    select window_id, strategy_id, forecast_source, n_days, first_settled_date, last_settled_date
    from {{ ref('rpt_storage_strategy_summary') }}
),

windows as (
    select distinct window_id, basis
    from {{ ref('dim_window_day') }}
    where basis in ('replay', 'live')
)

select 'trading' as book, s.window_id, s.strategy_id, s.n_days, r.n_days as book_of_record_days
from trading s
join windows w using (window_id)
join trading r on r.window_id = s.window_id and r.strategy_id = 'band_fade_k100' and r.forecast_source = w.basis
where s.n_days <> r.n_days
   or s.first_settled_date <> r.first_settled_date
   or s.last_settled_date <> r.last_settled_date

union all

select 'storage' as book, s.window_id, s.strategy_id, s.n_days, r.n_days
from storage s
join windows w using (window_id)
join storage r on r.window_id = s.window_id and r.strategy_id = 'model_p50' and r.forecast_source = w.basis
where s.n_days <> r.n_days
   or s.first_settled_date <> r.first_settled_date
   or s.last_settled_date <> r.last_settled_date

union all

-- Every replay or live window with a book-of-record row has every compared strategy on it.
select 'missing row' as book, w.window_id, s.strategy_id, null, null
from windows w
cross join (select strategy_id, book from {{ ref('dim_strategy') }} where book in ('trading', 'storage')) s
left join trading t on t.window_id = w.window_id and t.strategy_id = s.strategy_id
left join storage g on g.window_id = w.window_id and g.strategy_id = s.strategy_id
where t.strategy_id is null and g.strategy_id is null
  and exists (select 1 from trading r where r.window_id = w.window_id and r.strategy_id = 'band_fade_k100')
  and exists (select 1 from storage r where r.window_id = w.window_id and r.strategy_id = 'model_p50')
