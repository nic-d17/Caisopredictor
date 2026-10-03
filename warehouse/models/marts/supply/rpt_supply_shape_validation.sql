-- Shape validation of every simulated resource against CAISO's SP15 day-ahead fleet forecast
-- (solar or wind MW), per full Pacific calendar year. Correlation is scale-free, so no capacity
-- proxy is needed within a year. It validates shape and timing, not absolute energy: the fleet
-- series is itself a forecast, of a growing fleet of mixed plants. 2026 is excluded for wind
-- (the fleet forecast level jumps for an unverified reason). Ad hoc resources are included,
-- so the `simulate` command can print the row of the site it was given.
with hours_in_year as (
    select year, cast(count(*) as integer) as hours_in_year
    from {{ ref('dim_hour') }}
    group by year
),

joined as (
    select
        g.resource_id,
        r.technology,
        g.ts_utc,
        h.opr_date,
        h.year,
        g.potential_mw,
        case r.technology
            when 'solar' then fc.solar_forecast_mw
            else fc.wind_forecast_mw
        end as fleet_forecast_mw,
        p.lmp_usd_mwh
    from {{ ref('stg_resources__generation') }} g
    join {{ ref('dim_resource') }} r using (resource_id)
    join {{ ref('dim_hour') }} h using (ts_utc)
    join {{ ref('stg_caiso__renewable_forecast_dam') }} fc using (ts_utc)
    left join {{ ref('fct_dam_prices_hourly') }} p on p.node = r.node and p.ts_utc = g.ts_utc
),

yearly_max as (
    select resource_id, year, max(fleet_forecast_mw) as fleet_max_mw
    from joined
    group by resource_id, year
),

hourly as (
    select
        j.resource_id,
        any_value(j.technology)                                   as technology,
        j.year,
        cast(count(*) as integer)                                 as n_hours,
        corr(j.potential_mw, j.fleet_forecast_mw)                 as corr_with_fleet_forecast,
        -- hours in which the fleet forecast exceeds 1% of its yearly maximum: daylight for solar
        corr(j.potential_mw, j.fleet_forecast_mw)
            filter (where j.fleet_forecast_mw > 0.01 * m.fleet_max_mw)
                                                                  as corr_daylight_hours,
        -- value factors over the priced hours of the same year, same definition as
        -- rpt_supply_resource_yearly
        (sum(j.potential_mw * j.lmp_usd_mwh) filter (where j.lmp_usd_mwh is not null)
            / nullif(sum(j.potential_mw) filter (where j.lmp_usd_mwh is not null), 0))
            / nullif(avg(j.lmp_usd_mwh), 0)                       as resource_value_factor,
        (sum(j.fleet_forecast_mw * j.lmp_usd_mwh) filter (where j.lmp_usd_mwh is not null)
            / nullif(sum(j.fleet_forecast_mw) filter (where j.lmp_usd_mwh is not null), 0))
            / nullif(avg(j.lmp_usd_mwh), 0)                       as fleet_value_factor
    from joined j
    join yearly_max m using (resource_id, year)
    group by j.resource_id, j.year
),

daily as (
    select
        resource_id,
        year,
        opr_date,
        sum(potential_mw)      as resource_mwh,
        sum(fleet_forecast_mw) as fleet_mwh
    from joined
    group by resource_id, year, opr_date
),

daily_corr as (
    select resource_id, year, corr(resource_mwh, fleet_mwh) as corr_daily_energy
    from daily
    group by resource_id, year
)

select
    h.resource_id,
    h.year,
    h.technology,
    h.n_hours,
    h.corr_with_fleet_forecast,
    h.corr_daylight_hours,
    d.corr_daily_energy,
    h.resource_value_factor,
    h.fleet_value_factor
from hourly h
join daily_corr d using (resource_id, year)
join hours_in_year y using (year)
where cast(h.n_hours as double) / y.hours_in_year >= 0.98
  and not (h.technology = 'wind' and h.year = 2026)
