-- The storage book per asset, strategy and evaluation window, on the book's day set
-- (int_pnl__storage_days): net PnL after degradation, per MW-day, and against the bound and
-- the two naive baselines on the same days. usd_per_kw_year is published only for a full
-- calendar year with at least 98% of its days settled: a window of a few summer months is not
-- an annual figure. The annualisation uses 365 days (battery_sim.summarize's definition, kept
-- so the parity with the simulator is exact; it understates a 366-day year by 0.27%).
-- The battery commits a self-schedule on a point forecast; a real resource bids economically.
with day_set as (
    select window_id, basis, asset_id, opr_date
    from {{ ref('int_pnl__storage_days') }}
),

windows as (
    select distinct window_id, n_days_in_window, is_full_calendar_year
    from {{ ref('dim_window_day') }}
),

daily as (
    select
        d.window_id,
        p.asset_id,
        p.strategy_id,
        p.forecast_source,
        p.opr_date,
        p.net_pnl_usd
    from {{ ref('fct_pnl_daily') }} p
    join day_set d
      on d.asset_id = p.asset_id
     and d.opr_date = p.opr_date
     and {{ window_applies('d.basis', 'p.forecast_source') }}
    where p.book = 'storage'
      and p.is_fully_settled
),

totals as (
    select
        window_id,
        asset_id,
        strategy_id,
        any_value(forecast_source)  as forecast_source,
        count(*)                    as n_days,
        min(opr_date)               as first_settled_date,
        max(opr_date)               as last_settled_date,
        sum(net_pnl_usd)            as net_pnl_usd
    from daily
    group by window_id, asset_id, strategy_id
),

bound as (
    select window_id, asset_id, net_pnl_usd as perfect_net_pnl_usd
    from totals
    where strategy_id = 'perfect_foresight'
),

naive_recent as (
    select window_id, asset_id, net_pnl_usd as naive_recent_net_pnl_usd
    from totals
    where strategy_id = 'naive_recent'
),

naive_weekly as (
    select window_id, asset_id, net_pnl_usd as naive_weekly_net_pnl_usd
    from totals
    where strategy_id = 'naive_weekly'
),

-- Two strategies that commit the same schedule settle to the same dollars; floating-point
-- summation can order them either way, so a day is "beaten" only by more than a micro-dollar.
beating as (
    select
        s.window_id,
        s.asset_id,
        s.strategy_id,
        count(*) filter (where s.net_pnl_usd > n.net_pnl_usd + 1e-6) as days_beating_naive_recent
    from daily s
    join daily n
      on n.window_id = s.window_id
     and n.asset_id = s.asset_id
     and n.opr_date = s.opr_date
     and n.strategy_id = 'naive_recent'
    group by s.window_id, s.asset_id, s.strategy_id
)

select
    t.asset_id,
    t.strategy_id,
    t.window_id,
    t.forecast_source,
    cast(t.n_days as integer)                                   as n_days,
    cast(w.n_days_in_window as integer)                         as n_days_in_window,
    t.first_settled_date,
    t.last_settled_date,
    t.net_pnl_usd,
    t.net_pnl_usd / t.n_days / a.power_mw                       as usd_per_mw_day,
    case when w.is_full_calendar_year and t.n_days >= 0.98 * w.n_days_in_window
         then t.net_pnl_usd / t.n_days / a.power_mw * 365.0 / 1000.0 end
                                                                as usd_per_kw_year,
    t.net_pnl_usd / nullif(b.perfect_net_pnl_usd, 0.0)          as capture_vs_perfect,
    t.net_pnl_usd - r.naive_recent_net_pnl_usd                  as value_vs_naive_recent_usd,
    t.net_pnl_usd - k.naive_weekly_net_pnl_usd                  as value_vs_naive_weekly_usd,
    cast(coalesce(g.days_beating_naive_recent, 0) as integer)   as days_beating_naive_recent
from totals t
join windows w using (window_id)
join {{ ref('battery_assets') }} a using (asset_id)
left join bound b using (window_id, asset_id)
left join naive_recent r using (window_id, asset_id)
left join naive_weekly k using (window_id, asset_id)
left join beating g using (window_id, asset_id, strategy_id)
