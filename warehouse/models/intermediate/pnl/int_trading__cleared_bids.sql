-- Every virtual bid against the published prices of its hour. A bid clears on a strict
-- inequality: supply when the day-ahead price is above the offer, demand when it is below the
-- bid, a price-taking bid (null limit) always; a tie does not clear (the conservative reading
-- for a paper position; the supply book delivers at >=, stated once in docs/pnl.md). While the
-- day-ahead price is not published, clearing is unknown: cleared_mw is null, not zero.
-- The award is paid the cleared day-ahead price, never the bid price (uniform-price auction).
with priced as (
    select
        b.strategy_id,
        b.forecast_source,
        b.node,
        b.target_date,
        b.ts_utc,
        b.side,
        b.bid_mw,
        b.limit_price_usd_mwh,
        b.info_cutoff_utc,
        b.forecast_issued_at_utc,
        b.info_max_da_ts_utc,
        p.da_lmp_usd_mwh,
        p.rt_fmm_lmp_usd_mwh,
        coalesce(p.rt_price_status, 'missing') as rt_price_status,
        case
            when p.da_lmp_usd_mwh is null then null
            when b.side = 'supply'
                 and (b.limit_price_usd_mwh is null or p.da_lmp_usd_mwh > b.limit_price_usd_mwh)
                then b.bid_mw
            when b.side = 'demand'
                 and (b.limit_price_usd_mwh is null or p.da_lmp_usd_mwh < b.limit_price_usd_mwh)
                then b.bid_mw
            else 0.0
        end as cleared_mw
    from {{ ref('stg_positions__virtual_bids') }} b
    left join {{ ref('fct_prices_hourly') }} p
      on p.node = b.node
     and p.ts_utc = b.ts_utc
)

select
    *,
    -- 0.0 - x rather than -x: a demand bid that did not clear is +0.0, not -0.0.
    case side when 'supply' then cleared_mw else 0.0 - cleared_mw end as position_mw,
    case
        when cleared_mw is null then 'pending'
        when cleared_mw > 0 then 'cleared'
        else 'not_cleared'
    end as clearing_status
from priced
