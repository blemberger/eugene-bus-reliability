-- mart_route_daily and mart_stop_route_daily were rebuilt at every analysis build and read by
-- nothing: the site's numbers per route, stop and hour come from mart_lateness and
-- mart_trend_daily. dbt doesn't remove tables of models that no longer exist, so this does.
-- Safe to run more than once.
DROP TABLE IF EXISTS marts.mart_route_daily;
DROP TABLE IF EXISTS marts.mart_stop_route_daily;
