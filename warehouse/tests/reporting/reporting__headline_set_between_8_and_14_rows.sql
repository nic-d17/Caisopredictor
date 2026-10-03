-- The README results block is the headline_metrics seed rendered in display order: between 8
-- and 14 rows, enough for the storage, trading, supply and forecast rows the README reads in
-- that order and few enough to stay one screen. Every other published row is on
-- docs/results.md. A row here means the seed grew past the block or shrank below it.
select count(*) as n_rows
from {{ ref('headline_metrics') }}
having count(*) < 8 or count(*) > 14
