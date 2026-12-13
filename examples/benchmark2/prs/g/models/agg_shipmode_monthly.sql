-- PR g: three more measures over the same rows (more columns read, same plan).
{{ config(materialized='table') }}

select date_trunc('month', ship_date) as month, ship_mode,
       sum(price) as gross, count(*) as lines,
       sum(price * (1 - discount)) as net, sum(quantity) as units, sum(tax) as tax
from {{ ref('fct_lineitem') }}
group by 1, 2
