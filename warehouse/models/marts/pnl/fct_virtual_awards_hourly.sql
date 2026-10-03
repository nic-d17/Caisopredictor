-- The trading book's hourly fact: every virtual bid with its clearing, the prices of the hour
-- and the hour's PnL, which the ledger nets away into two legs. pnl_usd is the signed award
-- times the day-ahead/real-time spread; a bid that did not clear earns exactly zero, a cleared
-- bid whose hour lacks four fifteen-minute intervals is unsettled (null), and a bid whose
-- day-ahead price is unpublished is pending (null). hour_block comes from dim_hour and is what
-- the attribution stratifies the spread by.
select
    b.strategy_id,
    b.forecast_source,
    b.node,
    b.ts_utc,
    h.opr_date,
    h.hour_seq,
    h.he_pt,
    h.hour_block,
    b.side,
    b.bid_mw,
    b.limit_price_usd_mwh,
    b.info_cutoff_utc,
    b.forecast_issued_at_utc,
    b.info_max_da_ts_utc,
    b.da_lmp_usd_mwh,
    b.rt_fmm_lmp_usd_mwh,
    b.rt_price_status,
    b.da_lmp_usd_mwh - b.rt_fmm_lmp_usd_mwh    as dart_usd_mwh,
    b.cleared_mw,
    b.position_mw,
    b.clearing_status,
    case
        when b.cleared_mw is null then null
        when b.cleared_mw = 0 then 0.0
        else b.position_mw * (b.da_lmp_usd_mwh - b.rt_fmm_lmp_usd_mwh)
    end                                        as pnl_usd,
    case
        when b.cleared_mw is null then false
        when b.cleared_mw = 0 then true
        else b.rt_fmm_lmp_usd_mwh is not null
    end                                        as is_settled
from {{ ref('int_trading__cleared_bids') }} b
join {{ ref('dim_hour') }} h on h.ts_utc = b.ts_utc
