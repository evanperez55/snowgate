{{ config(materialized='table') }}

select ordered_at as order_date, sum(amount) as revenue
from {{ ref('fct_orders') }}
group by 1
