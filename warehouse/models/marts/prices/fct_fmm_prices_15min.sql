-- The fifteen-minute price store the books read: every FMM interval with its components, its
-- hour and operating date, and its price status. The one incremental model of the warehouse.
--
-- Watermark on LOAD time, not event time. Real-time prices arrive provisional and are confirmed
-- or corrected by later fetches, and the backfill lands older tranches after newer ones; the
-- obvious event-time filter (`opr_date >= max(opr_date) - lookback`) would silently drop
-- back-filled rows and old corrections. `fetched_at_utc` moves on every row a fetch writes or
-- confirms, so `fetched_at_utc >= max(fetched_at_utc)` selects exactly what changed since the
-- last build, whatever its interval date. The `>=` (not `>`) matters: a build between two chunk
-- promotions of one ingest run must not miss the later chunk, which carries the same stamp. The
-- `coalesce` matters too: the first build runs on the header-only placeholder, whose max() is
-- null, and must leave an empty table rather than fail.
--
-- delete+insert on (node, interval_start_utc) replaces a corrected row; it never deletes a row
-- its source lost (a branch switch, a revert of a raw-file commit), which the singular test
-- prices__fmm_15min_matches_files turns into a red build. `make clean` or `--full-refresh`
-- after any change to lake/raw/fmm_lmp/ that is not an upsert through `ingest run`.
{{
    config(
        materialized='incremental',
        incremental_strategy='delete+insert',
        unique_key=['node', 'interval_start_utc'],
        on_schema_change='fail',
    )
}}

with intervals as (
    select
        node,
        interval_start_utc,
        lmp_usd_mwh,
        mce_usd_mwh,
        mcc_usd_mwh,
        mcl_usd_mwh,
        mghg_usd_mwh,
        fetched_at_utc,
        {{ hour_start_utc('interval_start_utc') }} as ts_utc_hour
    from {{ ref('stg_caiso_rt__fmm_lmp') }}
    {% if is_incremental() %}
    where fetched_at_utc >= (
        select coalesce(max(fetched_at_utc), timestamptz '1970-01-01 00:00:00+00') from {{ this }}
    )
    {% endif %}
)

select
    i.node,
    i.interval_start_utc,
    i.lmp_usd_mwh,
    i.mce_usd_mwh,
    i.mcc_usd_mwh,
    i.mcl_usd_mwh,
    i.mghg_usd_mwh,
    i.fetched_at_utc,
    i.ts_utc_hour,
    h.opr_date,
    cast(minute(i.interval_start_utc at time zone 'UTC') / 15 + 1 as integer) as interval_in_hour,
    {{ rt_price_status('i.fetched_at_utc', 'i.interval_start_utc') }} as price_status
from intervals i
left join {{ ref('dim_hour') }} h on h.ts_utc = i.ts_utc_hour
