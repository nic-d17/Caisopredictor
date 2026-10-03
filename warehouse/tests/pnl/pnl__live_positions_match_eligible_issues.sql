-- Live positions come only from position-eligible issues, and every position-eligible issue
-- produces them: the Python rule that selects live issues for the books is the twin of
-- int_forecasts__issues.is_position_eligible, and the two must agree in both directions. A
-- live bid also names the issue stamp of its file.
with eligible as (
    select node, target_date, issued_at_utc
    from {{ ref('int_forecasts__issues') }}
    where is_position_eligible
),

live_bids as (
    select node, target_date, forecast_issued_at_utc
    from {{ ref('stg_positions__virtual_bids') }}
    where forecast_source = 'live' and strategy_id = 'band_fade_k100'
    group by node, target_date, forecast_issued_at_utc
),

live_dispatch as (
    select target_date
    from {{ ref('stg_positions__battery_dispatch_control') }}
    where forecast_source = 'live' and strategy_id = 'model_p50'
    group by target_date
)

select 'bid without an eligible issue' as problem, b.target_date
from live_bids b
left join eligible e
  on e.node = b.node and e.target_date = b.target_date and e.issued_at_utc = b.forecast_issued_at_utc
where e.target_date is null

union all

select 'eligible issue without bids' as problem, e.target_date
from eligible e
left join live_bids b on b.node = e.node and b.target_date = e.target_date
where b.target_date is null

union all

select 'dispatch without an eligible issue' as problem, d.target_date
from live_dispatch d
left join eligible e on e.target_date = d.target_date
where e.target_date is null

union all

select 'eligible issue without dispatch' as problem, e.target_date
from eligible e
left join live_dispatch d on d.target_date = e.target_date
where d.target_date is null
