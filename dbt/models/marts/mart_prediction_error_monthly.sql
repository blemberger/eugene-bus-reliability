-- How far off the sign's predictions were, counted per calendar month in 5-second steps: the
-- long memory behind the "Likely in" ranges (mart_prediction_error_ranges). The table it is
-- counted from, fct_prediction_errors (one row per prediction), is kept in full for the latest
-- weeks only; these counts stay for every month.
--
-- One row per (month, route, time of day, timepoint or not, horizon band, error step).
-- error_bucket_s is the lower edge of the step: 15 covers errors of 15 to 19 s.
-- Built as macros/monthly.sql describes; never rebuilt from scratch (full_refresh: false),
-- because the detail of earlier months is gone.

{{ config(
    materialized='incremental',
    incremental_strategy='delete+insert',
    unique_key='month',
    full_refresh=false,
    indexes=[{'columns': ['month']}]
) }}

select counted.*, now() as built_at
from (
    select
        date_trunc('month', service_date)::date as month,
        route_id,
        {{ day_part('hour_local') }} as day_part,
        is_timepoint,
        {{ horizon_band('horizon_min') }} as horizon_band,
        (floor(error_s / 5.0) * 5)::int as error_bucket_s,
        count(*) as n
    from {{ ref('fct_prediction_errors') }}
    where horizon_min between 0 and 30
    {% if is_incremental() %}
      and service_date >= {{ open_months_start() }}
      {{ months_still_whole(ref('fct_prediction_errors')) }}
    {% endif %}
    group by 1, 2, 3, 4, 5, 6
) counted
{% if is_incremental() %}
where {{ monthly_due() }}
{% endif %}
