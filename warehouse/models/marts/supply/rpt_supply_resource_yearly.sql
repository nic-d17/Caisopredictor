-- Capacity factor, value factor and realized price per resource, supply strategy and Pacific
-- calendar year. Value factor is a property of the generation SHAPE (capture price of the
-- potential output over the flat price), identical across strategies; the per-strategy
-- economics are the realized figures per potential MWh. A partial year is flagged, never
-- featured: Jan-Jun alone gives a solar value factor near 0.08 only because the window is
-- spring-heavy.
with hours_in_year as (
    select year, cast(count(*) as integer) as hours_in_year
    from {{ ref('dim_hour') }}
    group by year
),

yearly as (
    select
        resource_id,
        strategy_id,
        year,
        cast(count(*) as integer)                         as n_hours,
        sum(potential_mw)                                 as potential_mwh,
        sum(delivered_mw)                                 as delivered_mwh,
        avg(da_lmp_usd_mwh)                               as flat_price_usd_mwh,
        sum(potential_mw * da_lmp_usd_mwh)                as shape_weighted_price_sum,
        sum(revenue_usd)                                  as revenue_usd,
        coalesce(sum(potential_mw) filter (where da_lmp_usd_mwh < 0), 0.0)
                                                          as potential_mwh_in_negative_hours
    from {{ ref('fct_resource_generation_hourly') }}
    group by resource_id, strategy_id, year
),

derived as (
    select
        y.resource_id,
        y.strategy_id,
        y.year,
        r.technology,
        r.origin,
        r.ac_mw,
        y.n_hours,
        h.hours_in_year,
        cast(y.n_hours as double) / h.hours_in_year               as coverage,
        y.potential_mwh,
        y.delivered_mwh,
        y.flat_price_usd_mwh,
        y.shape_weighted_price_sum / nullif(y.potential_mwh, 0)  as capture_price_usd_mwh,
        y.revenue_usd / nullif(y.potential_mwh, 0)               as realized_price_usd_per_potential_mwh,
        y.revenue_usd / nullif(y.delivered_mwh, 0)               as capture_price_delivered_usd_mwh,
        y.revenue_usd,
        y.potential_mwh_in_negative_hours
    from yearly y
    join {{ ref('dim_resource') }} r using (resource_id)
    join hours_in_year h using (year)
)

select
    resource_id,
    strategy_id,
    year,
    technology,
    origin,
    ac_mw,
    n_hours,
    hours_in_year,
    coverage,
    -- 0.98, not 1: one missing weather hour must not demote a year.
    coverage >= 0.98                                               as is_full_year,
    potential_mwh,
    delivered_mwh,
    1.0 - delivered_mwh / nullif(potential_mwh, 0)                 as curtailed_share,
    potential_mwh / (ac_mw * n_hours)                              as capacity_factor,
    flat_price_usd_mwh,
    capture_price_usd_mwh,
    capture_price_usd_mwh / nullif(flat_price_usd_mwh, 0)          as value_factor,
    realized_price_usd_per_potential_mwh,
    realized_price_usd_per_potential_mwh / nullif(flat_price_usd_mwh, 0)
                                                                   as value_factor_realized,
    capture_price_delivered_usd_mwh,
    revenue_usd,
    revenue_usd / ac_mw / n_hours * 8760                           as revenue_per_mw_year,
    potential_mwh_in_negative_hours / nullif(potential_mwh, 0)     as share_energy_in_negative_price_hours
from derived
