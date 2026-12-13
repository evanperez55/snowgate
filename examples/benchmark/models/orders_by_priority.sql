-- PR: view -> table (a new recurring build).
{{ config(materialized='view') }}

select priority, status, count(*) as orders, sum(amount) as revenue
from {{ ref('stg_orders') }}
group by 1, 2
