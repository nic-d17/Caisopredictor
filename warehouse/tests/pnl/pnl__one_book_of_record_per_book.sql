-- Exactly one book-of-record strategy per book.
select book, count(*) filter (where is_book_of_record) as n_book_of_record
from {{ ref('dim_strategy') }}
group by book
having count(*) filter (where is_book_of_record) <> 1
