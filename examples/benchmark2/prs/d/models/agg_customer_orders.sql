-- PR d: only orders from 1997 on.
{{ config(materialized='table') }}

select customer_id, count(*) as orders, sum(amount) as lifetime_value,
       max(order_date) as last_order
from {{ ref('fct_orders') }}
where order_date >= '1997-01-01'
group by 1
