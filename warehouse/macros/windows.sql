{# An evaluation window applies to a row when its basis equals the row's forecast source, or when
   the row carries no forecast (baselines, bounds, supply) and is reported on every window. Which
   days a window covers is dim_window_day; which days a baseline is compared on is decided in the
   report that compares it. #}
{% macro window_applies(basis, forecast_source) -%}
    (({{ basis }}) = ({{ forecast_source }}) or ({{ forecast_source }}) = 'none')
{%- endmacro %}
