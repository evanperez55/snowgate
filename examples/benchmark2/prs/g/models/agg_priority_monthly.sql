-- PR g: only orders from 1996 on (a narrower filter, on SMALL).
{{ config(materialized='table', snowflake_warehouse='SNOWGATE_VAL_S') }}

select date_trunc('month', order_date) as month, priority, count(*) as orders,
       sum(amount) as amount
from {{ ref('fct_orders') }}
where order_date >= '1996-01-01'
group by 1, 2
