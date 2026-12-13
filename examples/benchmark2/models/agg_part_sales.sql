{{ config(materialized='table') }}

select p.p_brand as brand, p.p_type as part_type,
       sum(l.price * (1 - l.discount)) as revenue, sum(l.quantity) as units
from {{ ref('fct_lineitem') }} l
join {{ source('tpch', 'part') }} p on p.p_partkey = l.part_id
group by 1, 2
