-- PR b: view -> table.
{{ config(materialized='table') }}

select d.segment, d.nation, count(*) as customers, sum(a.lifetime_value) as lifetime_value,
       avg(a.orders) as avg_orders
from {{ ref('dim_customer') }} d
join {{ ref('agg_customer_orders') }} a on a.customer_id = d.customer_id
group by 1, 2
