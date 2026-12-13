-- PR e: a join that fans out (one row per customer and tag, 10 tags). The model itself
-- grows 10x, and so does what every model reading it has to process: top_customers is
-- unchanged in this PR and should get slower. The downstream test.
{{ config(materialized='table') }}

select c.c_custkey as customer_id, c.c_name as name, c.c_mktsegment as segment,
       n.n_name as nation, c.c_acctbal as balance, t.tag
from {{ source('tpch', 'customer') }} c
join {{ source('tpch', 'nation') }} n on n.n_nationkey = c.c_nationkey
cross join (select seq4() as tag from table(generator(rowcount => 10))) t
