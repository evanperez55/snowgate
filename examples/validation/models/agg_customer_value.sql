{{ config(materialized='table', snowflake_warehouse='SNOWGATE_VAL_XS') }}

select customer_id, count(*) as orders, sum(amount) as lifetime_value, max(order_date) as last_order
from {{ ref('fct_orders') }}
group by 1
