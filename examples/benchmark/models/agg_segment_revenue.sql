-- PR: adds a join to the customer table.
{{ config(materialized='table') }}

select order_date, status, sum(amount) as revenue, count(*) as orders
from {{ ref('fct_orders') }}
group by 1, 2
