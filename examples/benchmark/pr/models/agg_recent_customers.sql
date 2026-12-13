-- PR: keeps only orders from 1997 on (about a quarter of the date range). RAW.ORDERS is
-- sorted by date, so the filter should prune micro-partitions.
{{ config(materialized='table') }}

select customer_id, count(*) as orders, sum(amount) as revenue
from {{ ref('stg_orders') }}
where order_date >= '1997-01-01'
group by 1
