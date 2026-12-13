select id as customer_id, name, region
from {{ ref('raw_customers') }}
