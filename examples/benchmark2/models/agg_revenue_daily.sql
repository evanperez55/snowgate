{{ config(materialized='table') }}

select ship_date, sum(price * (1 - discount)) as revenue, sum(quantity) as units,
       count(*) as lines
from {{ ref('fct_lineitem') }}
group by 1
