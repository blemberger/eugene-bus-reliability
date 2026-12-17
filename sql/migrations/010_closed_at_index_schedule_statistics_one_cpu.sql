-- 1. rt.prediction_history's closed_at index (BRIN) only covered the pages that existed at the
--    table's last VACUUM, about a week back; every query by closed_at read all the pages added
--    since. The Status page's "revised in the last 5 minutes" took 26 s and hit the 20 s limit.
--    With autosummarize, autovacuum adds each block of pages to the index as it fills. The
--    function call brings the index up to date now (about half a minute the first time).
ALTER INDEX rt.prediction_history_closed_at_idx SET (autosummarize = on);
DO $$ BEGIN PERFORM brin_summarize_new_values('rt.prediction_history_closed_at_idx'); END $$;

-- 2. Statistics of the schedule tables. Autovacuum never re-gathered them for the small ones
--    after a new schedule version was loaded, so Postgres planned the analysis from statistics
--    of the versions before (eugene_bus_reliability/gtfs_static.py now gathers them after each
--    load).
ANALYZE gtfs.feed_version;
ANALYZE gtfs.agency;
ANALYZE gtfs.routes;
ANALYZE gtfs.stops;
ANALYZE gtfs.calendar;
ANALYZE gtfs.calendar_dates;
ANALYZE gtfs.trips;
ANALYZE gtfs.stop_times;
ANALYZE gtfs.shapes;

-- 3. The dashboard's queries run without helper processes (one CPU: sql/schema/030_roles.sql).
ALTER ROLE ltd_reader SET max_parallel_workers_per_gather = 0;
