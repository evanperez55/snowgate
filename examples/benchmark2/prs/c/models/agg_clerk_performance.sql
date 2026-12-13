-- PR c only: a new model with a window function.
{{ config(materialized='table') }}

select clerk, date_trunc('month', order_date) as month, count(*) as orders,
       sum(amount) as amount,
       rank() over (partition by date_trunc('month', order_date) order by sum(amount) desc)
           as rank_in_month
from {{ ref('fct_orders') }}
group by 1, 2
