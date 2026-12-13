-- PR a: adds distinct counts and two more measures.
{{ config(materialized='table') }}

select ship_date, sum(price * (1 - discount)) as revenue, sum(quantity) as units,
       count(*) as lines, count(distinct order_id) as orders,
       count(distinct part_id) as parts, avg(discount) as avg_discount, sum(tax) as tax
from {{ ref('fct_lineitem') }}
group by 1
