-- PR b: table -> incremental (rebuilds the last three months on every run).
{{ config(
    materialized='incremental',
    incremental_strategy='delete+insert',
    unique_key=['month', 'ship_mode']
) }}

select date_trunc('month', ship_date) as month, ship_mode,
       sum(price) as gross, count(*) as lines
from {{ ref('fct_lineitem') }}
{% if is_incremental() %}
where ship_date >= (select dateadd(month, -2, max(month)) from {{ this }})
{% endif %}
group by 1, 2
