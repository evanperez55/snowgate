{{ config(materialized='table') }}

select order_id, customer_id, status, amount, order_date, priority
from {{ ref('stg_orders') }}
