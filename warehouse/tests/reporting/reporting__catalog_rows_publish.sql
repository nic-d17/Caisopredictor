-- Every row of the metric catalog publishes at least one metric. rpt_published_metrics joins
-- the catalog on (source_model, measure) and nothing else notices a row that matches no
-- unpivoted measure: a misspelt measure, or one left out of its source CTE's unpivot list,
-- would drop the metric silently and the results page would simply lack the row. The metric
-- id ends with the catalog's metric key, which is how a published row is traced to its
-- catalog row here.
select c.source_model, c.measure, c.metric_key
from {{ ref('metric_catalog') }} c
left join {{ ref('rpt_published_metrics') }} p
    on p.source_model = c.source_model
   and ends_with(p.metric_id, '.' || c.metric_key)
where p.metric_id is null
