{{ config(materialized='table') }}

select date_trunc('month', ship_date) as month, ship_mode,
       sum(price) as gross, count(*) as lines
from {{ ref('fct_lineitem') }}
group by 1, 2
