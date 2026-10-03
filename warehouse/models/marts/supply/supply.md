{% docs supply__resource_id %}
A simulated renewable resource: a `supply_resources` seed row (origin `portfolio`) or a
`python -m caiso_platform simulate` scenario (origin `adhoc`). Described in `dim_resource`.
{% enddocs %}

{% docs supply__value_factor %}
Capture price of the resource's potential output over the time-weighted flat price of the same
hours: `sum(potential_mw * price) / sum(potential_mw) / avg(price)`. A property of the
generation shape, identical for every strategy; the per-strategy economics are
`value_factor_realized` (revenue per potential MWh over the flat price). Never "capture rate",
which the battery simulation uses for model revenue over perfect-foresight revenue.
{% enddocs %}

{% docs supply__hour_label %}
The simulator labels each hour by its UTC start (`ts_utc`), the day-ahead price convention.
Open-Meteo stamps radiation at the end of the averaged hour, so radiation stamped T drives
the hour `ts_utc = T - 1 h` with the sun geometry evaluated at T - 30 min.
{% enddocs %}

{% docs supply__limits %}
Hub price, not the plant's node (desert solar nodes clear below the hub in solar hours, so hub
pricing overstates solar revenue by an unmeasured basis); day-ahead energy only; no imbalance,
ancillary services, resource adequacy, RECs, PPA or tax credits; one weather grid point per
plant; perfect-foresight curtailment against the cleared DA price; a new plant is assumed not
to move prices; wind is materially less certain than solar.
{% enddocs %}
