{{ config(
    materialized='incremental',
    unique_key='order_id',
    incremental_predicates=["DBT_INTERNAL_DEST.order_date >= dateadd(day, -60, '1998-08-02'::date)"]
) }}

select order_id, customer_id, status, amount, order_date, priority, clerk
from {{ ref('stg_orders') }}
{% if is_incremental() %}
-- TPC-H data is static: reprocess the last 30 days to simulate a daily load.
where order_date >= (select dateadd(day, -30, max(order_date)) from {{ this }})
{% endif %}
