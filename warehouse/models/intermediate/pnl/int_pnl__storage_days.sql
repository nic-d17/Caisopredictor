-- The storage book's day set, defined once: per evaluation window and asset, the days a
-- summary row counts. On replay and live windows these are the days on which the book of
-- record (`model_p50` of the window's source) is fully settled, so the baselines are compared
-- on the forecast's days and never on their own longer history. On history windows, where
-- only the baselines and the bound apply, they are the days on which every compared strategy
-- is fully settled (the naive series lack a few days after each DST change).
with daily as (
    select opr_date, asset_id, strategy_id, forecast_source, is_fully_settled
    from {{ ref('fct_pnl_daily') }}
    where book = 'storage'
),

compared as (
    select
        w.window_id,
        w.basis,
        s.asset_id,
        s.strategy_id,
        s.forecast_source
    from (select distinct window_id, basis from {{ ref('dim_window_day') }}) w
    join (select distinct asset_id, strategy_id, forecast_source from daily) s
      on {{ window_applies('w.basis', 's.forecast_source') }}
),

candidates as (
    select
        w.window_id,
        w.basis,
        w.opr_date,
        c.asset_id,
        c.strategy_id,
        c.forecast_source,
        coalesce(d.is_fully_settled, false) as is_fully_settled
    from {{ ref('dim_window_day') }} w
    join compared c using (window_id)
    left join daily d
      on d.asset_id = c.asset_id
     and d.strategy_id = c.strategy_id
     and d.forecast_source = c.forecast_source
     and d.opr_date = w.opr_date
)

select
    window_id,
    basis,
    asset_id,
    opr_date
from candidates
group by window_id, basis, asset_id, opr_date
having case
    when basis = 'history' then bool_and(is_fully_settled)
    else bool_or(strategy_id = 'model_p50' and forecast_source = basis and is_fully_settled)
end
