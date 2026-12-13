-- PR g: the top 1,000 customers per nation, not the top 100 (same plan, more rows out).
{{ config(materialized='table') }}

select d.nation, d.customer_id, d.name, a.lifetime_value, a.orders
from {{ ref('agg_customer_orders') }} a
join {{ ref('dim_customer') }} d on d.customer_id = a.customer_id
qualify row_number() over (partition by d.nation order by a.lifetime_value desc) <= 1000
