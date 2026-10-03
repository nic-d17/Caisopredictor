-- Every bid is formed from information available at its cutoff: a live bid's forecast was
-- issued at or before the bid deadline of its delivery date, every cutoff is that deadline,
-- and the last day-ahead hour a baseline read lies before 00:00 Pacific of the delivery date.
select
    b.strategy_id,
    b.forecast_source,
    b.target_date,
    b.ts_utc,
    b.side,
    b.info_cutoff_utc,
    b.forecast_issued_at_utc,
    b.info_max_da_ts_utc
from {{ ref('stg_positions__virtual_bids') }} b
join {{ ref('dim_date') }} d on d.opr_date = b.target_date
where b.info_cutoff_utc <> d.bid_deadline_utc
   or b.forecast_issued_at_utc > b.info_cutoff_utc
   or b.info_max_da_ts_utc >= d.first_ts_utc
   or b.ts_utc < d.first_ts_utc
   or b.ts_utc > d.last_ts_utc
