{{ config(materialized='table') }}

select region, sum(amount) as revenue
from {{ ref('fct_orders') }}
group by 1
