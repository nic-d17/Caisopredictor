-- Every source_model of the metric catalog is a model of this project: a catalog row that
-- names a model that does not exist (a typo, a renamed report) would silently publish nothing,
-- because rpt_published_metrics joins the catalog on (source_model, measure).
{% set models = [] %}
{% if execute %}
    {% for node in graph.nodes.values() if node.resource_type == 'model' %}
        {% do models.append(node.name) %}
    {% endfor %}
{% endif %}
select source_model, measure
from {{ ref('metric_catalog') }}
where source_model not in (
    '__no_model__'{% for name in models %}, '{{ name }}'{% endfor %}
)
