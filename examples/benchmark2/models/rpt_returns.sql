{{ config(materialized='table') }}

select ship_date, ship_mode, count(*) as returned_lines, sum(price) as returned_value
from {{ ref('fct_lineitem') }}
where return_flag = 'R' and ship_date >= '1995-01-01'
group by 1, 2
