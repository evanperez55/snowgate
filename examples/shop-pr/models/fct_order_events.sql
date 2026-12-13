{{ config(materialized='incremental', unique_key='order_id') }}

select order_id, customer_id, amount, ordered_at, current_timestamp as loaded_at
from {{ ref('stg_orders') }}
