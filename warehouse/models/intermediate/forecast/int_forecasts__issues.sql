-- One row per issued forecast file: when it was issued relative to the bid deadline, how far
-- ahead it looked, whether it is complete, and whether it may enter the k=1 books.
--
-- issue_status: `reissue_file` for a run that found a pre-deadline file in place (the file name
-- carries `.reissue-`); `untagged` for the two files written before issue provenance existed;
-- `live` when issued at or before 10:00 Pacific on the day before delivery; `late` otherwise.
-- The scorecard treats untagged files as live; the books do not, because by commit time those
-- files were post-deadline runs.
--
-- horizon_days is the target date minus the Pacific date of the issue. Production issues at
-- k=1, but two k=2 weather snapshots exist, so a k=2 file is possible and must not enter the
-- k=1 books: position eligibility requires horizon_days = 1.
with files as (
    select
        file_name,
        any_value(node)            as node,
        any_value(target_date)     as target_date,
        any_value(is_reissue_file) as is_reissue_file,
        max(issued_at_utc)         as issued_at_utc,
        any_value(model_gen)       as model_gen,
        any_value(n_rows_in_file)  as n_rows_in_file,
        any_value(expected_hours)  as expected_hours,
        count(*) filter (where ts_utc is null) as n_unresolved_rows
    from {{ ref('stg_forecaster__issued_forecasts') }}
    group by file_name
),

classified as (
    select
        *,
        {{ bid_deadline_utc('target_date') }} as bid_deadline_utc,
        case
            when is_reissue_file then 'reissue_file'
            when issued_at_utc is null then 'untagged'
            when issued_at_utc <= {{ bid_deadline_utc('target_date') }} then 'live'
            else 'late'
        end as issue_status,
        cast(date_diff('day', {{ operating_date('issued_at_utc') }}, target_date) as integer)
            as horizon_days,
        n_rows_in_file = expected_hours and n_unresolved_rows = 0 as is_complete
    from files
)

select
    file_name,
    node,
    target_date,
    is_reissue_file,
    issued_at_utc,
    model_gen,
    bid_deadline_utc,
    issue_status,
    horizon_days,
    n_rows_in_file,
    expected_hours,
    is_complete,
    issue_status = 'live' and is_complete and horizon_days = 1 as is_position_eligible
from classified
