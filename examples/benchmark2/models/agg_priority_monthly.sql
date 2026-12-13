-- Control on SMALL, unchanged in every PR.
{{ config(materialized='table', snowflake_warehouse='SNOWGATE_VAL_S') }}

select date_trunc('month', order_date) as month, priority, count(*) as orders,
       sum(amount) as amount
from {{ ref('fct_orders') }}
group by 1, 2
