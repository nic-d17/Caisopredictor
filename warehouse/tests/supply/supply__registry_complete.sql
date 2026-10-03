-- Every supply_resources seed row is in the landed registry as a portfolio resource: a site
-- missing from the weather files, or a technology the simulator does not know, fails here.
{{ config(tags=['portfolio_only']) }}
select s.resource_id
from {{ ref('supply_resources') }} s
left join {{ ref('stg_resources__registry') }} r
    on r.resource_id = s.resource_id and r.origin = 'portfolio'
where r.resource_id is null
