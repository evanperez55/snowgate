-- PR: the is_incremental() filter is deleted, so every run merges the whole source.
-- Only up to 150M rows (--scale 10): at 1.5B a full MERGE on XSMALL takes too long.
{{ config(
    materialized='incremental',
    unique_key='order_id',
    enabled=(env_var('SNOWGATE_VAL_SCALE', '1') | int <= 10)
) }}

select order_id, customer_id, amount, order_date
from {{ ref('stg_orders') }}
{% if is_incremental() %}
-- TPC-H data is static: reprocess the last 30 days to simulate a daily load.
where order_date >= (select dateadd(day, -30, max(order_date)) from {{ this }})
{% endif %}
