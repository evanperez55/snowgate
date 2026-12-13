select o_orderkey as order_id, o_custkey as customer_id, o_orderstatus as status,
       o_totalprice as amount, o_orderdate as order_date, o_orderpriority as priority,
       o_clerk as clerk
from {{ source('raw2', 'orders') }}
