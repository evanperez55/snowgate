-- PR c: reports every year, not 1995 on.
{{ config(materialized='table') }}

select ship_date, ship_mode, count(*) as returned_lines, sum(price) as returned_value
from {{ ref('fct_lineitem') }}
where return_flag = 'R'
group by 1, 2
