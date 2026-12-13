-- PR: table -> view (the build goes away).
{{ config(materialized='table') }}

select case when amount >= 200000 then 'large' when amount >= 100000 then 'medium' else 'small' end
           as size_band,
       count(*) as orders,
       sum(amount) as revenue
from {{ ref('fct_orders') }}
group by 1
