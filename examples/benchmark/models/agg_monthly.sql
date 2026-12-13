-- Control, unchanged in the PR: how much a model's cost moves between phases on its own.
{{ config(materialized='table') }}

select date_trunc('month', order_date) as month, count(*) as orders, sum(amount) as revenue
from {{ ref('stg_orders') }}
group by 1
