{{ config(materialized='table') }}

select status, priority, date_trunc('year', order_date) as year,
       count(*) as orders, sum(amount) as amount
from {{ ref('fct_orders') }}
group by 1, 2, 3
