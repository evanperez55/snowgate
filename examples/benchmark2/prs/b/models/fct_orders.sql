-- PR b: merge -> delete+insert (same rows, same 30-day window).
{{ config(
    materialized='incremental',
    incremental_strategy='delete+insert',
    unique_key='order_id'
) }}

select order_id, customer_id, status, amount, order_date, priority, clerk
from {{ ref('stg_orders') }}
{% if is_incremental() %}
-- TPC-H data is static: reprocess the last 30 days to simulate a daily load.
where order_date >= (select dateadd(day, -30, max(order_date)) from {{ this }})
{% endif %}
