-- Control, unchanged in every PR.
{{ config(materialized='table') }}

select date_trunc('month', ship_date) as month, count(*) as late_lines
from {{ ref('fct_lineitem') }}
where receipt_date > dateadd(day, 20, ship_date)
group by 1
