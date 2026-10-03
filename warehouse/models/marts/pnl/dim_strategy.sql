select
    strategy_id,
    book,
    role,
    is_book_of_record,
    information_set,
    band_k,
    offer_floor_usd_mwh,
    description
from {{ ref('strategies') }}
