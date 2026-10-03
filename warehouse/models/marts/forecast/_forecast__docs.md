{% docs forecast__issue_status %}
How an issued forecast file stands against the 10:00 Pacific bid deadline of the day before
delivery: `live` (issued at or before the deadline), `late` (after it), `untagged` (a file
written before issue provenance was recorded; the scorecard counts these as live, the books do
not), `reissue_file` (a run that found a pre-deadline file in place and wrote next to it).
{% enddocs %}

{% docs forecast__is_skill_eligible %}
True when a forecast row may enter a skill figure: its day is complete (every hour of the Pacific
day is present) and it is out of sample (the P50 was not trained on that day). Live rows are
always out of sample; replay rows before the bundle's `train_end` are not.
{% enddocs %}

{% docs forecast__error_sign %}
`error_usd_mwh = p50 - actual`: positive means the forecast was too high. This is the sign the
forecaster prints as bias, and the opposite of the residual convention (`actual - p50`).
{% enddocs %}
