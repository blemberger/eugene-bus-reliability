-- The "honest countdown": for a prediction the sign is showing now, where has the bus
-- actually arrived, relative to what the sign said, in the past? One row per
-- (route, time of day, timepoint or not, horizon band) with the 10th, 50th and 90th
-- percentiles of the error (observed − predicted; positive = later than the sign).
-- Coarser rows (all times of day; all routes) are added so the app can fall back to them
-- when a specific combination has too few predictions.
--
-- Computed from the monthly counts (mart_prediction_error_monthly), every month of them, so
-- the ranges keep their whole history after the row-per-prediction table has let old days go.
-- The counts are in 5-second steps and a percentile is read off within its step, so it is
-- within 5 s of the one computed from the single predictions. Recomputed whenever the monthly
-- counts have been (once a day).

{{ config(**hourly_config()) }}

{{ hourly_start() }}
with h as (
    select route_id, day_part, is_timepoint, horizon_band, error_bucket_s, sum(n) as n
    from {{ ref('mart_prediction_error_monthly') }}
    group by 1, 2, 3, 4, 5
),

levels as (
    select 1 as level, route_id, day_part, is_timepoint, horizon_band, error_bucket_s, n from h
    union all
    select 2, route_id, null, is_timepoint, horizon_band, error_bucket_s, sum(n)
    from h group by route_id, is_timepoint, horizon_band, error_bucket_s
    union all
    select 3, null, null, is_timepoint, horizon_band, error_bucket_s, sum(n)
    from h group by is_timepoint, horizon_band, error_bucket_s
),

-- upto: predictions in this step and the ones below it; total: in the whole combination
running as (
    select
        *,
        sum(n) over (partition by level, route_id, day_part, is_timepoint, horizon_band
                     order by error_bucket_s) as upto,
        sum(n) over (partition by level, route_id, day_part, is_timepoint, horizon_band) as total
    from levels
),

routes as (
    select is_timepoint, horizon_band, count(distinct route_id) as n_routes
    from h group by 1, 2
)

select
    r.route_id,
    r.day_part,
    r.is_timepoint,
    r.horizon_band,
    max(r.total)::bigint                       as n_predictions,
    {{ percentile_from_steps(0.1) }}           as p10_error_s,
    {{ percentile_from_steps(0.5) }}           as p50_error_s,
    {{ percentile_from_steps(0.9) }}           as p90_error_s,
    (case when r.level = 3 then max(routes.n_routes)
          when r.route_id is null then 0 else 1 end)::bigint as n_routes
from running r
left join routes
  on routes.is_timepoint is not distinct from r.is_timepoint and routes.horizon_band = r.horizon_band
group by r.level, r.route_id, r.day_part, r.is_timepoint, r.horizon_band
) hourly_rows
{% if is_incremental() %}
where coalesce((select max(built_at) from {{ this }}), '-infinity')
      < (select max(built_at) from {{ ref('mart_prediction_error_monthly') }})
{% endif %}
