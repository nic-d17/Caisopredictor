-- ts_utc is a report DATE wearing a UTC costume: take the UTC calendar date explicitly.
-- Converting to Pacific would move every report to the previous day; casting under the session
-- zone would do the same for any reader whose session is not UTC.
select
    {{ utc_date('ts_utc') }} as report_date,
    outage_mw,
    outage_forced_mw
from {{ source('caiso', 'outages_daily') }}
