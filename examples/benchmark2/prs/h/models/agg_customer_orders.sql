-- PR h: ranks every customer by lifetime value (a window over all customers).
{{ config(materialized='table') }}

select customer_id, count(*) as orders, sum(amount) as lifetime_value,
       max(order_date) as last_order,
       rank() over (order by sum(amount) desc) as value_rank
from {{ ref('fct_orders') }}
group by 1
