{{ config(
    materialized='table',
    snowflake_warehouse='TRANSFORM_WH'
) }}

-- "simplify": rebuild the whole table, no more incremental edge cases
select o.order_id, o.customer_id, c.region, o.amount, o.ordered_at
from {{ ref('stg_orders') }} o
join {{ ref('stg_customers') }} c on o.customer_id = c.customer_id
