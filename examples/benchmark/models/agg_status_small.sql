-- Control, unchanged in the PR. Runs on SMALL in both phases, so SMALL is shared when
-- agg_customer_value moves there.
{{ config(materialized='table', snowflake_warehouse='SNOWGATE_VAL_S') }}

select status, priority, count(*) as orders, sum(amount) as revenue
from {{ ref('fct_orders') }}
group by 1, 2
