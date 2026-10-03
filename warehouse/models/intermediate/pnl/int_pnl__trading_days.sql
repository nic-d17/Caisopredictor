-- The trading book's day set, defined once: per evaluation window, the days on which every
-- strategy compared on that window has a fully priced position-day in the spine (a day-ahead
-- price and four fifteen-minute intervals in every bid hour). A window compares the strategies
-- of its own forecast source plus the baselines (`window_applies`), so on replay and live
-- windows the set is the book-of-record strategy's bid days on which no baseline has a
-- real-time gap: the intersection, which keeps n_days equal across the rows a reader compares.
with compared as (
    select
        w.window_id,
        w.basis,
        s.strategy_id,
        s.forecast_source
    from (select distinct window_id, basis from {{ ref('dim_window_day') }}) w
    join (
        select distinct strategy_id, forecast_source
        from {{ ref('int_pnl__position_days') }}
        where book = 'trading'
    ) s on {{ window_applies('w.basis', 's.forecast_source') }}
),

candidates as (
    select
        w.window_id,
        w.basis,
        w.opr_date,
        c.strategy_id,
        c.forecast_source,
        coalesce(p.has_all_prices, false) as has_all_prices
    from {{ ref('dim_window_day') }} w
    join compared c using (window_id)
    left join {{ ref('int_pnl__position_days') }} p
      on p.book = 'trading'
     and p.strategy_id = c.strategy_id
     and p.forecast_source = c.forecast_source
     and p.opr_date = w.opr_date
)

select
    window_id,
    basis,
    opr_date
from candidates
group by window_id, basis, opr_date
having bool_and(has_all_prices)
