{{ config(materialized='table') }}

select ordered_at as order_date, region, sum(amount) as revenue, count(*) as orders
from {{ ref('fct_orders') }}
group by 1, 2
