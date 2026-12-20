-- How close the sign's countdown was, counted per calendar month for each stop, route, day of
-- the week, hour and minutes ahead: what the Predictions page shows for one stop over all data.
-- The table it is counted from, fct_countdown_samples (one row per arrival and minutes ahead),
-- is kept in full for the latest weeks only; these counts stay for every month.
--
-- Counts the arrivals in the comparison (in_comparison), as the page does, at the minutes
-- ahead the page offers (AHEAD_CHOICES in app/views/accuracy.py): a quarter of the rows that
-- all fifteen would take. A choice added there has no months before the day it is added here.
-- Built as macros/monthly.sql describes; never rebuilt from scratch (full_refresh: false),
-- because the detail of earlier months is gone.

{{ config(
    materialized='incremental',
    incremental_strategy='delete+insert',
    unique_key='month',
    full_refresh=false,
    indexes=[{'columns': ['month']}, {'columns': ['stop_id', 'ahead_min']}]
) }}

select counted.*, now() as built_at
from (
    select
        date_trunc('month', service_date)::date as month,
        stop_id,
        route_id,
        weekday_type,
        extract(isodow from service_date)::int as isodow,
        hour_local,
        ahead_min,
        count(*) as n,
        count(*) filter (where abs(error_s) <= 120) as n_within_2min,
        count(*) filter (where abs(error_s) <= 180) as n_within_3min,
        count(*) filter (where abs(error_s) <= 300) as n_within_5min
    from {{ ref('fct_countdown_samples') }}
    where in_comparison and ahead_min in (2, 5, 10, 15)
    {% if is_incremental() %}
      and service_date >= {{ open_months_start() }}
      {{ months_still_whole(ref('fct_countdown_samples')) }}
    {% endif %}
    group by 1, 2, 3, 4, 5, 6, 7
) counted
{% if is_incremental() %}
where {{ monthly_due() }}
{% endif %}
