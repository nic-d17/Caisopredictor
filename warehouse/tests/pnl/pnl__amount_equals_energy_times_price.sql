-- amount_usd = energy_mwh * price_usd_mwh on every settled line (1e-6), and an unsettled line
-- has a null amount: nothing is settled at zero.
select ledger_id, book, leg, energy_mwh, price_usd_mwh, amount_usd, is_settled
from {{ ref('fct_settlement_hourly') }}
where (is_settled and abs(amount_usd - energy_mwh * price_usd_mwh) > 1e-6)
   or (is_settled and price_usd_mwh is null)
   or (not is_settled and (amount_usd is not null or price_usd_mwh is not null))
   or energy_mwh is null
   or energy_mwh = 0
