-- PR f: late lines split by the order's priority (a join to fct_orders).
{{ config(materialized='table') }}

select date_trunc('month', l.ship_date) as month, o.priority, count(*) as late_lines
from {{ ref('fct_lineitem') }} l
join {{ ref('fct_orders') }} o on o.order_id = l.order_id
where l.receipt_date > dateadd(day, 20, l.ship_date)
group by 1, 2
