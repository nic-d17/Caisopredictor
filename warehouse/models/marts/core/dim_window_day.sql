-- One row per evaluation window and Pacific operating date inside it. Every windowed report joins
-- its facts here, so "which days does a window cover" is decided in exactly one place.
select
    w.window_id,
    w.basis,
    d.opr_date,
    w.start_date,
    w.end_date,
    cast(date_diff('day', w.start_date, w.end_date) + 1 as integer) as n_days_in_window,
    (year(w.start_date) = year(w.end_date)
     and month(w.start_date) = 1 and day(w.start_date) = 1
     and month(w.end_date) = 12 and day(w.end_date) = 31) as is_full_calendar_year
from {{ ref('evaluation_windows') }} w
join {{ ref('dim_date') }} d on d.opr_date between w.start_date and w.end_date
