-- The three books side by side by month: the book-of-record strategy of each book over its
-- fully settled days. Books are simulations of different sizes and are never summed into a
-- portfolio; a reader compares them next to each other, not added up.
select
    d.month_start,
    p.book,
    p.strategy_id,
    p.asset_id,
    p.forecast_source,
    cast(count(*) as integer)       as n_days,
    sum(p.market_revenue_usd)       as market_revenue_usd,
    sum(p.degradation_usd)          as degradation_usd,
    sum(p.net_pnl_usd)              as net_pnl_usd
from {{ ref('fct_pnl_daily') }} p
join {{ ref('dim_date') }} d using (opr_date)
where p.is_book_of_record
  and p.is_fully_settled
group by d.month_start, p.book, p.strategy_id, p.asset_id, p.forecast_source
