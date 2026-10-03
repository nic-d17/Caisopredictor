-- The DST days of the hour dimension, checked against hand-written expectations: a 25-hour day
-- carries he_pt 2 twice and he_caiso 25 once; a 23-hour day has no HE 3; the day after is
-- ordinary again. Driven from the expected rows, so a date missing from the spine fails too.
with expected (opr_date, n_rows, n_he2, n_he3, n_he25) as (
    values
        (date '2025-11-02', 25, 2, 1, 1),
        (date '2026-11-01', 25, 2, 1, 1),
        (date '2026-03-08', 23, 1, 0, 0),
        (date '2026-03-09', 24, 1, 1, 0)
),

actual as (
    select
        opr_date,
        count(*)                              as n_rows,
        count(*) filter (where he_pt = 2)     as n_he2,
        count(*) filter (where he_pt = 3)     as n_he3,
        count(*) filter (where he_caiso = 25) as n_he25
    from {{ ref('dim_hour') }}
    where opr_date in (select opr_date from expected)
    group by 1
)

select
    e.opr_date,
    e.n_rows as expected_rows,
    a.n_rows,
    a.n_he2,
    a.n_he3,
    a.n_he25
from expected e
left join actual a using (opr_date)
where a.opr_date is null
   or a.n_rows <> e.n_rows
   or a.n_he2 <> e.n_he2
   or a.n_he3 <> e.n_he3
   or a.n_he25 <> e.n_he25
