-- The positions step of every update, and three of its data checks, pick the latest days of
-- rt.vehicle_position by start_date. No index started with that column, so each of the four
-- read the whole table (1.7 GB in December 2026, growing every day) at every update.
-- Building it takes about a minute. The poller's insert waits for it, so about a minute of
-- snapshots is not collected: the same gap as the poller's restart at any deploy.
SELECT to_regclass('rt.vehicle_position_start_date_idx') IS NULL AS index_missing \gset
\if :index_missing
\echo building an index on the bus-position table (about a minute)...
CREATE INDEX vehicle_position_start_date_idx ON rt.vehicle_position (start_date);
ANALYZE rt.vehicle_position;
\endif
