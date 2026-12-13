{{ config(materialized='table') }}

select c.customer_id, r.region as other_region
from {{ ref('stg_customers') }} c
cross join (select distinct region from {{ ref('stg_customers') }}) r
