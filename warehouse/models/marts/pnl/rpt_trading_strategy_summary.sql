-- The trading book per strategy, forecast source, evaluation window and fee scenario, on the
-- book's day set (int_pnl__trading_days: the days every compared strategy has fully priced).
--
-- With a_h the signed cleared MW of an hour, x_h its day-ahead minus real-time spread and B(h)
-- its hour block, gross PnL is sum(a_h x_h). It is decomposed into what the position's
-- exposure earns from the unconditional spread (premium_flat = sum(a_h) * mean(x)), what its
-- hour-of-day pattern adds (hour_shape = sum(a_h * block_mean(B(h))) - premium_flat: the
-- position is net supply by day and net demand by night, and the spread has an hour-of-day
-- structure, so a flat premium would leave that structure inside "selection"), and the
-- remainder, selection = gross - premium: what is left after the hour pattern is paid for,
-- the only number that could show forecast skill. The day is the unit of inference: daily
-- PnL (zero on a day with bids and no cleared hour) gives the mean, standard deviation and
-- t-statistic; nullif keeps a zero-variance series from producing a NaN. Fees are the
-- scenario's haircut per cleared MWh plus the bid segment fee on every submitted bid.
-- Simulated paper positions, price-taker, 1 MW, hub-settled, before uplift.
with day_set as (
    select window_id, basis, opr_date
    from {{ ref('int_pnl__trading_days') }}
),

windows as (
    select distinct window_id, n_days_in_window
    from {{ ref('dim_window_day') }}
),

-- Every bid of a strategy on a day of the window's day set, when the window compares it.
bids as (
    select
        a.strategy_id,
        a.forecast_source,
        d.window_id,
        a.opr_date,
        a.ts_utc,
        a.hour_block,
        a.bid_mw,
        a.dart_usd_mwh,
        a.position_mw,
        a.pnl_usd,
        a.rt_price_status
    from {{ ref('fct_virtual_awards_hourly') }} a
    join day_set d
      on d.opr_date = a.opr_date
     and {{ window_applies('d.basis', 'a.forecast_source') }}
),

-- One row per bid hour: the two sides of an hour share one spread and at most one clears.
hours as (
    select
        strategy_id,
        forecast_source,
        window_id,
        opr_date,
        ts_utc,
        any_value(hour_block)                       as hour_block,
        any_value(dart_usd_mwh)                     as dart_usd_mwh,
        max(bid_mw)                                 as bid_mw,
        sum(position_mw)                            as a_h,
        sum(pnl_usd)                                as pnl_usd,
        count(*)                                    as n_bids,
        bool_or(rt_price_status = 'provisional')    as is_provisional
    from bids
    group by strategy_id, forecast_source, window_id, opr_date, ts_utc
),

block_means as (
    select
        strategy_id,
        forecast_source,
        window_id,
        hour_block,
        avg(dart_usd_mwh) as block_mean
    from hours
    group by strategy_id, forecast_source, window_id, hour_block
),

attributed as (
    select
        h.*,
        b.block_mean,
        h.a_h * b.block_mean as premium_h
    from hours h
    join block_means b using (strategy_id, forecast_source, window_id, hour_block)
),

daily as (
    select
        strategy_id,
        forecast_source,
        window_id,
        opr_date,
        sum(pnl_usd)                    as daily_pnl,
        sum(pnl_usd) - sum(premium_h)   as daily_selection,
        bool_or(is_provisional)         as is_provisional
    from attributed
    group by strategy_id, forecast_source, window_id, opr_date
),

ranked as (
    select
        *,
        row_number() over (partition by strategy_id, forecast_source, window_id
                           order by daily_pnl desc, opr_date) as pnl_rank
    from daily
),

by_day as (
    select
        strategy_id,
        forecast_source,
        window_id,
        count(*)                                            as n_days,
        count(*) filter (where is_provisional)              as n_days_provisional,
        min(opr_date)                                       as first_settled_date,
        max(opr_date)                                       as last_settled_date,
        avg(daily_pnl)                                      as mean_daily_pnl_usd,
        stddev_samp(daily_pnl)                              as sd_daily_pnl_usd,
        avg(daily_selection)                                as mean_daily_selection_usd,
        stddev_samp(daily_selection)                        as sd_daily_selection_usd,
        avg(case when daily_pnl > 0 then 1.0 else 0.0 end)  as share_positive_days,
        min(daily_pnl)                                      as worst_day_usd,
        sum(daily_pnl) - sum(case when pnl_rank <= 5 then daily_pnl else 0.0 end)
                                                            as pnl_ex_best5_days_usd
    from ranked
    group by strategy_id, forecast_source, window_id
),

by_hour as (
    select
        strategy_id,
        forecast_source,
        window_id,
        count(*)                                            as n_bid_hours,
        count(*) filter (where a_h > 0)                     as n_supply_hours,
        count(*) filter (where a_h < 0)                     as n_demand_hours,
        sum(n_bids)                                         as n_bids_submitted,
        sum(pnl_usd)                                        as gross_pnl_usd,
        sum(pnl_usd) filter (where a_h > 0)                 as pnl_supply_usd,
        sum(pnl_usd) filter (where a_h < 0)                 as pnl_demand_usd,
        avg(dart_usd_mwh)                                   as mean_dart_usd_mwh,
        sum(a_h)                                            as net_cleared_mwh,
        sum(abs(a_h))                                       as cleared_mwh,
        sum(premium_h)                                      as premium_usd,
        sum(abs(dart_usd_mwh) * bid_mw)                     as perfect_foresight_usd
    from attributed
    group by strategy_id, forecast_source, window_id
),

-- The attribution of a position that clears every hour (always_supply) is a mathematical zero
-- that floating-point summation returns as +-1e-11 with a sign that varies between builds;
-- anything below a nano-dollar is published as exactly zero.
assembled as (
    select
        h.strategy_id,
        h.forecast_source,
        h.window_id,
        f.fee_scenario_id,
        cast(d.n_days as integer)                                   as n_days,
        cast(w.n_days_in_window as integer)                         as n_days_in_window,
        cast(d.n_days_provisional as integer)                       as n_days_provisional,
        d.first_settled_date,
        d.last_settled_date,
        cast(h.n_bid_hours as integer)                              as n_bid_hours,
        cast(h.n_supply_hours as integer)                           as n_supply_hours,
        cast(h.n_demand_hours as integer)                           as n_demand_hours,
        h.gross_pnl_usd,
        h.net_cleared_mwh * h.mean_dart_usd_mwh                     as premium_flat_usd,
        h.premium_usd - h.net_cleared_mwh * h.mean_dart_usd_mwh     as hour_shape_usd,
        h.premium_usd,
        h.gross_pnl_usd - h.premium_usd                             as selection_usd,
        h.mean_dart_usd_mwh,
        h.perfect_foresight_usd,
        h.gross_pnl_usd / nullif(h.perfect_foresight_usd, 0.0)      as capture_vs_perfect,
        coalesce(h.pnl_supply_usd, 0.0)                             as pnl_supply_usd,
        coalesce(h.pnl_demand_usd, 0.0)                             as pnl_demand_usd,
        f.usd_per_cleared_mwh * h.cleared_mwh
            + f.usd_per_bid_segment * h.n_bids_submitted            as fees_usd,
        h.gross_pnl_usd
            - (f.usd_per_cleared_mwh * h.cleared_mwh
               + f.usd_per_bid_segment * h.n_bids_submitted)        as net_pnl_usd,
        d.mean_daily_pnl_usd,
        d.sd_daily_pnl_usd,
        d.mean_daily_pnl_usd / nullif(d.sd_daily_pnl_usd / sqrt(d.n_days), 0.0)
                                                                    as t_stat_daily_pnl,
        d.mean_daily_selection_usd,
        d.sd_daily_selection_usd,
        d.mean_daily_selection_usd / nullif(d.sd_daily_selection_usd / sqrt(d.n_days), 0.0)
                                                                    as t_stat_daily_selection,
        d.share_positive_days,
        d.worst_day_usd,
        d.pnl_ex_best5_days_usd
    from by_hour h
    join by_day d using (strategy_id, forecast_source, window_id)
    join windows w using (window_id)
    cross join {{ ref('fee_scenarios') }} f
)

select
    * replace (
        case when abs(hour_shape_usd) < 1e-9 then 0.0 else hour_shape_usd end
            as hour_shape_usd,
        case when abs(selection_usd) < 1e-9 then 0.0 else selection_usd end
            as selection_usd,
        case when abs(mean_daily_selection_usd) < 1e-9 then 0.0 else mean_daily_selection_usd end
            as mean_daily_selection_usd,
        case when abs(t_stat_daily_selection) < 1e-9 then 0.0 else t_stat_daily_selection end
            as t_stat_daily_selection
    )
from assembled
