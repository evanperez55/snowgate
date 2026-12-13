-- PR: adds a join to the customer table.
{{ config(materialized='table') }}

select o.order_date, o.status, c.c_mktsegment as segment,
       sum(o.amount) as revenue, count(*) as orders
from {{ ref('fct_orders') }} o
join {{ source('tpch', 'customer') }} c on c.c_custkey = o.customer_id
group by 1, 2, 3
