{% docs pnl__books %}
Three simulated books, each a paper position settled at the SP15 hub, price-taker, before
fees and uplift: `trading` (1 MW convergence bids, cleared against the day-ahead price and
liquidated at the hourly mean of the four fifteen-minute prices), `storage` (the daily LP of
`battery_sim.py` committed on a decision price and settled at the day-ahead price, with a
non-cash degradation line) and `supply` (simulated generation at the day-ahead price under an
offer floor). The books are simulations of different sizes and are never summed.
{% enddocs %}

{% docs pnl__tie_rule %}
A virtual bid clears on a strict inequality: a limit equal to the clearing price does not
clear (the conservative reading for a paper position). The supply book delivers at
`da_lmp_usd_mwh >= offer_floor_usd_mwh`: a zero-price hour is delivered at zero revenue, since
the floor means "do not sell below".
{% enddocs %}

{% docs pnl__attribution %}
With `a_h` the signed cleared MW of an hour, `x_h` its day-ahead minus real-time spread and
`B(h)` its hour block: `gross_pnl_usd = sum(a_h * x_h)`;
`premium_flat_usd = sum(a_h) * mean(x_h)` (the exposure times the unconditional premium);
`premium_usd = sum(a_h * block_mean(B(h)))` (the exposure by hour block times that block's
premium); `hour_shape_usd = premium_usd - premium_flat_usd`; `selection_usd = gross_pnl_usd -
premium_usd`, the headline: what is left after the hour pattern is paid for. The premium is
stratified by hour block because the position is hour-shaped (net supply by day, net demand
by night), so a flat premium would leave the hour-of-day structure of the spread inside
"selection". The day is the unit of inference.
{% enddocs %}

{% docs pnl__day_set %}
Every windowed figure is computed on the book's day set, defined once per book
(`int_pnl__trading_days`, `int_pnl__storage_days`): on replay and live windows the days of the
book-of-record strategy of that forecast source, on which every compared strategy is fully
priced; on history windows the days on which every compared strategy is fully settled. So
`n_days` is equal across the rows a reader compares, and a baseline is never reported on its
own longer history next to a forecast-driven row.
{% enddocs %}

{% docs pnl__annualisation %}
`usd_per_kw_year = usd_per_mw_day * 365 / 1000`, published only when the window is a full
calendar year with at least 98% of its days settled, null otherwise: a window of a few summer
months is not an annual figure. The 365 is `battery_sim.summarize`'s definition, kept so the
parity with the simulator is exact; it understates a 366-day year by 0.27%.
{% enddocs %}

{% docs pnl__not_modelled %}
Not modelled: grid management charges, uplift beyond the fee scenarios, the flexible-ramp term
on virtual awards, collateral, price-correction make-whole, price impact, ancillary services,
resource adequacy, real-time re-optimisation of the battery, nodal basis. The battery commits a
self-schedule on a point forecast while a real resource bids economically.
{% enddocs %}
