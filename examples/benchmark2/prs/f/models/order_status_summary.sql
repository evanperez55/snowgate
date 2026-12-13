-- PR f: adds how many customers placed those orders (a count of distinct values).
{{ config(materialized='table') }}

select status, priority, date_trunc('year', order_date) as year,
       count(*) as orders, sum(amount) as amount,
       count(distinct customer_id) as customers
from {{ ref('fct_orders') }}
group by 1, 2, 3
