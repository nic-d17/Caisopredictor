-- Every number the README and docs/results.md quote, one row per metric. One unpivot per source
-- model, never one select per metric: a source table is turned into (measure, value) rows with
-- its key and window columns carried through, the metric_catalog seed decides which measures are
-- published and how they are labelled, and a baseline is resolved by one self-join per kind.
-- Adding a metric is a seed row; adding a source is one more CTE of the same shape.
--
-- Every row names a closed window of the evaluation_windows seed and depends on nothing but that
-- window and committed platform files: the table is identical on both warehouse builds.
with forecast as (
    -- rpt_forecast_skill, key (forecast_source, horizon_days, window_id). Horizon 1 is published
    -- on every window of the source's basis; the horizon curve (k = 1..7) on the pristine window
    -- only, and beyond horizon 1 only the MAE against the naive recent baseline survives the
    -- catalog join below. n_days is both a measure (scored days) and a column every row carries,
    -- hence the copy. No forecast day is provisional: skill is scored on published DA prices.
    select
        'rpt_forecast_skill'                                        as source_model,
        forecast_source || '.k' || horizon_days || '.' || window_id as key_path,
        forecast_source || '.k' || horizon_days || '.' || window_id as group_key,
        cast(null as varchar)                                       as strategy_id,
        horizon_days,
        measure,
        cast(value as double)                                       as value,
        window_id,
        n_days_scored                                               as n_days,
        n_days_in_window,
        0                                                           as n_days_provisional,
        first_date,
        last_date
    from (select r.*, r.n_days as n_days_scored from {{ ref('rpt_forecast_skill') }} r)
    unpivot (value for measure in (
        n_days, n_hours, mae_usd_mwh, mae_naive_recent_usd_mwh, mae_naive_weekly_usd_mwh,
        bias_usd_mwh, coverage_p10_p90, median_daily_mae_usd_mwh, days_beating_naive_recent))
    where horizon_days = 1 or window_id = 'oos_pristine'
),

full_years as (
    -- The seed's full-calendar-year windows, by year. A supply year is published only when a
    -- window row names it (a new year is a seed edit, not a side effect of the weather cache
    -- growing); its rows carry that window with its calendar days as n_days, since the yearly
    -- marts cover every priced hour of a year they keep (at least 98% of them).
    select distinct window_id, year(start_date) as year, n_days_in_window, start_date, end_date
    from {{ ref('dim_window_day') }}
    where is_full_calendar_year
),

supply_yearly as (
    -- rpt_supply_resource_yearly, key (resource_id, strategy_id, year); full years only. The
    -- group key leaves the strategy out so a strategy baseline can find its peer row.
    select
        'rpt_supply_resource_yearly'                        as source_model,
        resource_id || '.' || strategy_id || '.' || year    as key_path,
        resource_id || '.' || year                          as group_key,
        strategy_id,
        measure,
        cast(value as double)                               as value,
        window_id,
        n_days_in_window                                    as n_days,
        n_days_in_window,
        start_date                                          as first_date,
        end_date                                            as last_date
    from {{ ref('rpt_supply_resource_yearly') }}
    unpivot (value for measure in (
        capacity_factor, value_factor, flat_price_usd_mwh, capture_price_usd_mwh,
        realized_price_usd_per_potential_mwh, value_factor_realized,
        capture_price_delivered_usd_mwh, revenue_usd, revenue_per_mw_year,
        share_energy_in_negative_price_hours, curtailed_share))
    join full_years using (year)
    where is_full_year
),

supply_shape as (
    -- rpt_supply_shape_validation, key (resource_id, year); full years by construction.
    select
        'rpt_supply_shape_validation'   as source_model,
        resource_id || '.' || year      as key_path,
        resource_id || '.' || year      as group_key,
        cast(null as varchar)           as strategy_id,
        measure,
        cast(value as double)           as value,
        window_id,
        n_days_in_window                as n_days,
        n_days_in_window,
        start_date                      as first_date,
        end_date                        as last_date
    from {{ ref('rpt_supply_shape_validation') }}
    unpivot (value for measure in (
        corr_with_fleet_forecast, corr_daylight_hours, corr_daily_energy,
        resource_value_factor, fleet_value_factor))
    join full_years using (year)
),

prices as (
    -- fct_dam_prices_daily by history window: the mean TB4 spread over complete days at the hub.
    select
        'fct_dam_prices_daily'  as source_model,
        window_id               as key_path,
        window_id               as group_key,
        cast(null as varchar)   as strategy_id,
        measure,
        cast(value as double)   as value,
        window_id,
        n_days,
        n_days_in_window,
        first_date,
        last_date
    from (
        select
            w.window_id,
            any_value(w.n_days_in_window)   as n_days_in_window,
            cast(count(*) as integer)       as n_days,
            min(p.opr_date)                 as first_date,
            max(p.opr_date)                 as last_date,
            avg(p.tb4_spread_usd_mwh)       as tb4_spread_usd_mwh
        from {{ ref('fct_dam_prices_daily') }} p
        join {{ ref('dim_window_day') }} w using (opr_date)
        where w.basis = 'history' and p.is_complete_day and p.node = '{{ var("node") }}'
        group by w.window_id
    )
    unpivot (value for measure in (tb4_spread_usd_mwh))
),

-- The storage and trading summaries join here as two more CTEs of the same shape (key path,
-- group key without the strategy, strategy_id, measure, value, window columns,
-- n_days_provisional where the source carries it). A catalog row whose measure is missing from
-- its CTE's unpivot list, or misspelt, publishes nothing, and the singular test
-- reporting__catalog_rows_publish fails the build on it: a red build there means a measure name.
unpivoted as (
    select * from forecast
    union all by name
    select * from supply_yearly
    union all by name
    select * from supply_shape
    union all by name
    select * from prices
),

published as (
    -- The catalog selects the measures that are published (a measure without a catalog row is
    -- not a metric) and may list one measure twice with two baselines: two rows, two ids.
    select
        u.*,
        c.metric_key,
        c.section,
        c.label,
        c.unit,
        c.baseline_kind,
        c.baseline_ref,
        c.baseline_label,
        c.caveat,
        c.section || '.' || u.key_path || '.' || c.metric_key as metric_id
    from unpivoted u
    join {{ ref('metric_catalog') }} c using (source_model, measure)
    -- the horizon curve: beyond horizon 1 only the MAE against the naive recent baseline
    where coalesce(u.horizon_days, 1) = 1 or c.metric_key = 'mae'
),

with_baselines as (
    -- A `measure` baseline is another column of the same source row; a `strategy` baseline is
    -- the same measure of the named strategy on the same group key (window, asset, year).
    select
        p.*,
        case p.baseline_kind
            when 'measure' then m.value
            when 'strategy' then s.value
        end as baseline_value
    from published p
    left join unpivoted m
        on p.baseline_kind = 'measure'
       and m.source_model = p.source_model
       and m.key_path = p.key_path
       and m.measure = p.baseline_ref
    left join unpivoted s
        on p.baseline_kind = 'strategy'
       and s.source_model = p.source_model
       and s.group_key = p.group_key
       and s.measure = p.measure
       and s.strategy_id = p.baseline_ref
)

select
    b.metric_id,
    b.section,
    b.label,
    b.value,
    b.unit,
    b.window_id,
    cast(b.n_days as integer)                                   as n_days,
    cast(b.n_days_in_window as integer)                         as n_days_in_window,
    cast(coalesce(b.n_days_provisional, 0) as integer)          as n_days_provisional,
    b.first_date,
    b.last_date,
    case when b.baseline_kind <> 'none' then b.baseline_label end as baseline_label,
    b.baseline_value,
    b.caveat,
    b.source_model,
    h.metric_id is not null                                     as is_headline,
    cast(h.display_order as integer)                            as display_order
from with_baselines b
left join {{ ref('headline_metrics') }} h using (metric_id)
