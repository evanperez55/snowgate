-- PR a: adds the supplier's nation (two more joins, one more grouping column).
{{ config(materialized='table') }}

select p.p_brand as brand, p.p_type as part_type, n.n_name as supplier_nation,
       sum(l.price * (1 - l.discount)) as revenue, sum(l.quantity) as units
from {{ ref('fct_lineitem') }} l
join {{ source('tpch', 'part') }} p on p.p_partkey = l.part_id
join {{ source('tpch', 'supplier') }} s on s.s_suppkey = l.supplier_id
join {{ source('tpch', 'nation') }} n on n.n_nationkey = s.s_nationkey
group by 1, 2, 3
