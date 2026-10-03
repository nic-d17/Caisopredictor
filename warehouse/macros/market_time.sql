{# All calendar arithmetic on instants lives here. `ts` must be TIMESTAMPTZ (an instant).
   AT TIME ZONE on a TIMESTAMPTZ returns the naive wall clock in that zone and does not depend on
   the session TimeZone. No model may use a form that does (cast(ts as date), hour(ts),
   date_trunc('hour', ts)): the profile pins the session to UTC, but a reader who opens the file
   with another session zone must see the same rows. #}
{% macro to_market_time(ts) -%}
    (({{ ts }}) at time zone '{{ var("market_tz") }}')
{%- endmacro %}

{% macro operating_date(ts) -%}
    cast({{ to_market_time(ts) }} as date)
{%- endmacro %}

{# Repo convention he_pt = Pacific clock hour + 1: skips 3 on the 23-hour day, repeats 2 on the 25-hour day. #}
{% macro hour_ending_clock(ts) -%}
    (hour({{ to_market_time(ts) }}) + 1)
{%- endmacro %}

{# Ordinal hour of the operating day, 1..23/24/25: always unique and gap-free. #}
{% macro hour_seq(ts) -%}
    (date_diff('hour',
               cast({{ operating_date(ts) }} as timestamp) at time zone '{{ var("market_tz") }}',
               {{ ts }}) + 1)
{%- endmacro %}

{# Instant of the day-ahead bid deadline for Pacific delivery date `d` (a DATE expression). #}
{% macro bid_deadline_utc(d) -%}
    ((cast({{ d }} as timestamp) - interval 1 day + interval '{{ var("bid_deadline_hour_pt") }}' hour)
        at time zone '{{ var("market_tz") }}')
{%- endmacro %}

{# The UTC calendar date of an instant, whatever the session zone. #}
{% macro utc_date(ts) -%}
    cast(({{ ts }}) at time zone 'UTC' as date)
{%- endmacro %}

{# The UTC clock hour (0..23) of an instant, whatever the session zone. #}
{% macro utc_hour(ts) -%}
    hour(({{ ts }}) at time zone 'UTC')
{%- endmacro %}

{# The UTC hour an instant falls in, as an instant: how sub-hourly rows join dim_hour.
   time_bucket on TIMESTAMPTZ is epoch arithmetic, so it is zone-independent for hour widths. #}
{% macro hour_start_utc(ts) -%}
    time_bucket(interval '1 hour', {{ ts }})
{%- endmacro %}
