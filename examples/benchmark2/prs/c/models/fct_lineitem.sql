-- PR c: reprocesses 120 days on every run, not 30.
{{ config(
    materialized='incremental',
    incremental_strategy='delete+insert',
    unique_key=['order_id', 'line_number']
) }}

select order_id, line_number, part_id, supplier_id, quantity, price, discount, tax,
       return_flag, line_status, ship_date, receipt_date, ship_mode
from {{ ref('stg_lineitem') }}
{% if is_incremental() %}
where ship_date >= (select dateadd(day, -120, max(ship_date)) from {{ this }})
{% endif %}
