-- PR d: SMALL -> XSMALL.
{{ config(materialized='table', snowflake_warehouse='SNOWGATE_VAL_XS') }}

select s.s_suppkey as supplier_id, s.s_name as supplier, n.n_name as nation,
       sum(l.price * (1 - l.discount)) as revenue
from {{ ref('fct_lineitem') }} l
join {{ source('tpch', 'supplier') }} s on s.s_suppkey = l.supplier_id
join {{ source('tpch', 'nation') }} n on n.n_nationkey = s.s_nationkey
group by 1, 2, 3
