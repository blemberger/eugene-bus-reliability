-- mart_prediction_direction_daily is mart_prediction_stop_daily added up: per day, route and
-- direction both must count the same arrivals (a failure here means a route's page and its
-- stops' pages would disagree).
with by_stop as (
    select service_date, route_id, direction_id, sum(n) as n, sum(sum_abs_s) as sum_abs_s
    from {{ ref('mart_prediction_stop_daily') }}
    where service_date >= current_date - 3  -- the days a build recomputes
    group by 1, 2, 3
),

added_up as (
    select service_date, route_id, direction_id, sum(n) as n, sum(sum_abs_s) as sum_abs_s
    from {{ ref('mart_prediction_direction_daily') }}
    where service_date >= current_date - 3
    group by 1, 2, 3
)

select
    coalesce(s.service_date, a.service_date) as service_date,
    coalesce(s.route_id, a.route_id)         as route_id,
    coalesce(s.direction_id, a.direction_id) as direction_id,
    s.n as n_by_stop, a.n as n_added_up
from by_stop s
full join added_up a
  on a.service_date = s.service_date and a.route_id = s.route_id
 and a.direction_id is not distinct from s.direction_id
where s.n is distinct from a.n or s.sum_abs_s is distinct from a.sum_abs_s
