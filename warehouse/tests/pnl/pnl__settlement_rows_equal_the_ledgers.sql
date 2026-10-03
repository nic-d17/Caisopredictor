-- The unified ledger holds exactly the rows of the three book ledgers: nothing is lost in the
-- joins to the hour and strategy dimensions, nothing is duplicated.
with counts as (
    select
        (select count(*) from {{ ref('int_ledger__trading') }})
        + (select count(*) from {{ ref('int_ledger__storage') }})
        + (select count(*) from {{ ref('int_ledger__supply') }})      as n_ledgers,
        (select count(*) from {{ ref('fct_settlement_hourly') }})     as n_unified
)

select * from counts where n_ledgers <> n_unified
