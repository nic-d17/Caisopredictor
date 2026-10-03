{% docs ts_utc %}
Interval START as a UTC instant (TIMESTAMPTZ). The only join key between hourly facts.
{% enddocs %}

{% docs opr_date %}
CAISO operating (trade) date in Pacific time. A day has 23, 24 or 25 hours.
{% enddocs %}

{% docs hour_seq %}
Ordinal hour of the Pacific operating day: 1..23, 1..24 or 1..25. Always unique and gap-free
within a date. Together with `opr_date` it is the only local-time key.
{% enddocs %}

{% docs he_pt %}
Hour ending in the forecaster's convention: Pacific clock hour + 1. It skips 3 on the 23-hour day
and repeats 2 on the 25-hour day, so it is a label, never a key.
{% enddocs %}

{% docs he_caiso %}
Hour ending as the OASIS interface specification labels it (`OPR_HR`): equal to `he_pt` except
that the repeated hour of the 25-hour day is 25. The 25-hour numbering is checked against
observed fifteen-minute-market payloads by a warehouse test.
{% enddocs %}

{% docs sign_convention %}
Positive `energy_mwh` is energy sold to the market (generation, discharge, a virtual supply
award); bought energy is negative. `amount_usd = energy_mwh * price_usd_mwh` is cash received by
the book on every line, so PnL is a plain sum. CAISO settlement statements use the same quantity
signs and the OPPOSITE dollar sign (a negative amount is a payment to the scheduling coordinator).
{% enddocs %}

{% docs forecast_source %}
Which forecast a position was built on: `live` (a file issued before the 10:00 Pacific bid
deadline on the day before delivery), `replay` (an offline reconstruction, out-of-sample days
only) or `none` (baselines, bounds and the supply book use no price forecast).
{% enddocs %}

{% docs price_status %}
`final`, `provisional` (real-time price inside the correction window), `first_fetch` (day-ahead
price: fetched once and never re-read), `missing` (not published or not ingested yet) or
`not_applicable` (non-cash lines).
{% enddocs %}

{% docs is_simulated %}
True on every row this repository produces: positions are simulated paper positions, not trades.
{% enddocs %}

{% docs window_id %}
A closed reporting window from the `evaluation_windows` seed. Published numbers quote these
windows and nothing else, so they do not move when production appends data.
{% enddocs %}

{% docs node %}
Settlement location: a CAISO pricing node or trading hub. Everything in this warehouse is priced
at the SP15 trading hub, `TH_SP15_GEN-APND`.
{% enddocs %}

{% docs book %}
`trading` (virtual bids), `storage` (battery arbitrage) or `supply` (simulated renewable
generation). The three books are independent simulations of different sizes and are never summed.
{% enddocs %}

{% docs strategy_id %}
Which rule produced the position: a strategy, a sensitivity, a baseline or a bound from the
`strategies` seed. Exactly one strategy per book is the book of record.
{% enddocs %}

{% docs asset_id %}
What holds the position: the 1 MW virtual position, a battery from `battery_assets`, or a
simulated resource from the landed resource registry.
{% enddocs %}

{% docs horizon_days %}
Days between the issue day and the delivery day. The forecaster issues at horizon 1 in
production; replay rows exist for horizons 1 to 7, and the books use horizon 1 only.
{% enddocs %}

{% docs p10 %}
10th percentile of the forecast distribution of the hourly day-ahead price, $/MWh.
{% enddocs %}

{% docs p50 %}
Median forecast of the hourly day-ahead price, $/MWh: the point forecast every book acts on.
{% enddocs %}

{% docs p90 %}
90th percentile of the forecast distribution of the hourly day-ahead price, $/MWh.
{% enddocs %}

{% docs settlement_status %}
`pending` while any line of the day lacks a price, `provisional` while a real-time price inside
its correction window is involved, `settled` otherwise. Dollars are null until the day is at
least provisional.
{% enddocs %}

{% docs hour_block %}
The forecaster's hour partition: night (HE 1-7), solar (HE 8-16), ramp (HE 17-21), eve (HE 22-24).
Attribution stratifies the unconditional day-ahead/real-time spread by this block.
{% enddocs %}
