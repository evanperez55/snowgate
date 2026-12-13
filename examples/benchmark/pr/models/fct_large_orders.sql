-- PR only: a new model. Scans all of fct_orders, writes a small slice.
{{ config(materialized='table') }}

select order_id, customer_id, amount, order_date
from {{ ref('fct_orders') }}
where amount > 400000
