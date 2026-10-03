-- The incremental price store must equal the files on every build. delete+insert replaces the
-- rows a fetch touched and never deletes a row its source lost, so a branch switch or a revert
-- of a raw-file commit leaves phantom rows behind; a row that is missing on either side, or
-- that differs in any component or in its fetch stamp, is a red build. Fix: `make clean`, or
-- `python -m caiso_platform dbt -- build --select fct_fmm_prices_15min --full-refresh`.
with store as (
    select * from {{ ref('fct_fmm_prices_15min') }}
),

files as (
    select * from {{ ref('stg_caiso_rt__fmm_lmp') }}
)

select
    coalesce(s.node, f.node) as node,
    coalesce(s.interval_start_utc, f.interval_start_utc) as interval_start_utc,
    case
        when s.node is null then 'missing from the incremental table'
        when f.node is null then 'phantom row not in the files'
        else 'differs from the files'
    end as problem
from store s
full outer join files f
    on f.node = s.node
   and f.interval_start_utc = s.interval_start_utc
where s.node is null
   or f.node is null
   or s.lmp_usd_mwh is distinct from f.lmp_usd_mwh
   or s.mce_usd_mwh is distinct from f.mce_usd_mwh
   or s.mcc_usd_mwh is distinct from f.mcc_usd_mwh
   or s.mcl_usd_mwh is distinct from f.mcl_usd_mwh
   or s.mghg_usd_mwh is distinct from f.mghg_usd_mwh
   or s.fetched_at_utc is distinct from f.fetched_at_utc
