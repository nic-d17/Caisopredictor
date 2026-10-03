{# Real-time prices are provisional for five business days (tariff section 35). A row is final once
   the UTC date of its last fetch is at least rt_final_after_days after the UTC date of the interval.
   Calendar dates, not instants: a fetch at a fixed time of day then settles whole days, so a
   daily refresh converges instead of leaving the last hours of every day provisional. #}
{% macro rt_price_status(fetched_at, interval_start) -%}
    case when {{ utc_date(fetched_at) }} >= {{ utc_date(interval_start) }} + {{ var("rt_final_after_days") }}
         then 'final' else 'provisional' end
{%- endmacro %}
