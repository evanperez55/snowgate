{{ config(materialized='table') }}

select order_date, priority, status, sum(amount) as revenue, count(*) as orders,
       avg(amount) as avg_amount
from {{ ref('fct_orders') }}
group by 1, 2, 3
