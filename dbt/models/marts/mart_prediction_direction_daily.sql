-- mart_prediction_stop_daily added up over the stops of each route and direction: what a
-- route's own page shows for one direction of the route. The page used to add up the
-- per-stop rows itself each time it was asked: 1 s for a small route and 6 s for EmX (that
-- table is over 500 MB), the slowest question on the page. These rows are a few hundred per
-- day. The same counts added in the same way, so the figures are the same to the digit
-- (the casts keep the columns' types as the page's query expects them).
-- Built incrementally (macros/incremental.sql): the days its source rebuilds and the three
-- before them, which costs nothing here and brings a day back in step by itself should one
-- build of this table ever fail. The first build takes every day the source has.

{{ config(
    materialized='incremental',
    incremental_strategy='delete+insert',
    unique_key='service_date',
    indexes=[{'columns': ['route_id', 'direction_id', 'service_date']}],
) }}

select
    service_date, weekday_type, route_id, direction_id, basis, ahead_min,
    sum(n)::bigint         as n,
    sum(sum_abs_s)::bigint as sum_abs_s,
    {%- for t in signed_error_thresholds() %}
    {%- set col = 'n_sle_' ~ ('m' ~ (-t) if t < 0 else t) ~ 's' %}
    sum({{ col }})::int as {{ col }}{{ "," if not loop.last }}
    {%- endfor %}
from {{ ref('mart_prediction_stop_daily') }}
{% if is_incremental() %}
where service_date >= {{ recent_start() }} - 3
{% endif %}
group by 1, 2, 3, 4, 5, 6
