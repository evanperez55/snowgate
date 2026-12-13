{{ config(materialized='table', snowflake_warehouse='TRANSFORM_WH', tags=['daily']) }}

select c.customer_id, c.name, c.region, count(o.order_id) as orders, sum(o.amount) as lifetime_value
from {{ ref('stg_customers') }} c
left join {{ ref('fct_orders') }} o on o.customer_id = c.customer_id
group by 1, 2, 3
