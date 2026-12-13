{{ config(
    materialized='incremental',
    unique_key='order_id',
    incremental_predicates=["DBT_INTERNAL_DEST.ordered_at > current_date - 7"],
    snowflake_warehouse='TRANSFORM_WH'
) }}

select o.order_id, o.customer_id, c.region, o.amount, o.ordered_at
from {{ ref('stg_orders') }} o
join {{ ref('stg_customers') }} c on o.customer_id = c.customer_id
{% if is_incremental() %}
where o.ordered_at > (select max(ordered_at) from {{ this }})
{% endif %}
