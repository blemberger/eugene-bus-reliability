# Design notes

## Matching realtime to schedule

Every realtime row identifies a stop event by `(trip_id, start_date, stop_sequence)`. The static side (`int_scheduled_stop_events`) is keyed the same way, with `start_date` = service date. Matching is therefore an equality join, not a heuristic; the heuristics live in one place, deriving *observed* arrivals from vehicle positions (`int_observed_arrivals`).

Why service date and not feed version on realtime rows: the feed doesn't know which download of the schedule you have. `int_feed_version_by_date` picks, for each date, the most recently downloaded feed version that covers it. A re-published feed therefore applies retroactively to earlier dates it covers, which is the right call (a re-publish is a correction).

## Service-day arithmetic

GTFS `stop_times` are seconds after "noon minus 12 hours" on the service date. Anchoring at noon rather than midnight is what makes DST days come out right; `24:05:00` is 00:05 the following calendar day. The poller's fallback service date (only used if a TripUpdate omits `start_date`, which LTD's doesn't) rolls over at 03:00 local.

## Storage volume, back of the envelope

At 30-second polls with ~100 active vehicles:

- `rt.fetch`: ~2,900 rows/day per feed, trivial.
- `rt.vehicle_position`: ≤ 290k rows/day (fewer, since a vehicle's `position_timestamp` often repeats between polls and is deduplicated). ~100 MB/month with indexes.
- `rt.prediction_*`: bounded by *changes*, not polls. Expect single-digit changes per trip-stop per day, so on the order of 100–500k rows/day. This is the figure `python -m eugene_bus_reliability report` measures; the "how often does a prediction change" section is there to check it.
- Raw archive: ~3 × 2,900 gzipped protobufs/day; a few hundred MB/month. Cheap object storage once it leaves the server.

Storing every poll's predictions verbatim would be ~3–5M rows/day. That is the design choice the change-only scheme exists to avoid.

## What the maintenance script does

`rt.prediction_current` is the upsert target, so it should stay about one service day wide. `sql/maintenance/close_out_stale_predictions.sql` moves rows for service dates older than two days into history. Idempotent; the scheduler (`eugene_bus_reliability/scheduler.py`) runs it daily, together with the schedule reload.

## Definitions

- **Lateness**: `observed_arrival − scheduled arrival`, at every stop (not only timepoints; between timepoints LTD's timetable is interpolated, and lateness was checked to grow smoothly between them). The site reports the median ("typical bus") and the 10th–90th percentile range ("8 in 10 buses"). `fct_stop_events.status` still classifies each arrival by the TCRP on-time window (no more than 60 s early, no more than 300 s late) for the live map's colours.
- **Prediction horizon**: `arrival_time − first_seen_at` for the prediction row in force at a given moment.
- **Prediction error**: `observed_arrival − arrival_time`, signed (positive = bus arrived after the prediction).
- **Observed arrival**: LTD's positions carry no stop fields, so each position is placed along the trip's route shape (a fraction 0–1 along it). Positions are walked in time order, each placed on the first pass of the shape ahead of where the bus had got to and within reach of its previous report (`macros/shape_walk.sql`), because on routes that use a street twice the nearest point on the whole shape can be the wrong pass. The running maximum removes GPS jitter, and the moment that fraction passes a stop is interpolated between the two reports either side (`int_observed_arrivals`). The feed's own "settled" time for stops already passed is recorded independently and the two are compared (`mart_method_agreement`).

## Known failure modes to measure, not assume

- Feed outages (gaps in `rt.fetch.header_timestamp`)
- Vehicles with stale GPS (`position_timestamp` not advancing while the feed header does)
- Trips cancelled without a `CANCELED` schedule relationship
- Trip ids in the feed that don't match the loaded schedule (the report counts these)

## Later layers, and why they wait

**Question interface.** An LLM that translates "which stop on route 11 is worst at 5 pm on weekdays?" into SQL against the marts, runs it, and answers. It is only as good as the marts it queries and the evaluation set that scores it, so it comes after both exist. The evaluation set — 30–50 questions with known answers computed directly in SQL — is the deliverable; the agent is the demo.

**Delay model.** Needs observed arrivals for ground truth and a few weeks of history for training. LTD's own prediction is the honest baseline; beating "current delay persists" is easy and beating the agency at short horizons is a coin flip because they see the same data. Longer horizons and day-ahead questions are where a learned model can win. Capped at a day; a negative result is published as such.

## Data growth and retention

Measured rates (October 2026, a full weekday): ~100k positions and ~520k superseded
predictions per day, ~550 MB/month of gzipped raw archive, and the database growing by
about 4 GB a month. Unchecked, that fills the server's 48 GB disk in well under a year.

Plan, in order of when it bites:

1. **Raw archive is permanent and cheap.** It stays on the server until it approaches
   half the disk, then moves monthly to object storage (S3/B2, cents per GB per month).
   `make replay` can rebuild any table from it, so the archive is the backup of the
   realtime layer; the schedule reloads from LTD; the analysis layer is recomputed.
2. **The analysis is built incrementally.** The heavy models (positions along the route,
   observed arrivals, stop events, prediction errors and the daily marts) recompute only the
   service days that are not final (today's, and yesterday's until an update has run 3 hours
   after it ended) and keep the rest (`dbt/macros/incremental.sql`); the positions step walks
   only the trips with a report since the last build. A build's cost stays flat as history grows. Past days are never recomputed automatically
   (`docs/deploy.md`, "Recomputing past days"). Each build logs its steps' times in `analytics.build_step_log`, shown in the
   dump. Summaries over all history (medians, percentiles: `mart_lateness`,
   `mart_stop_route_hourly`) are recomputed at most hourly (`dbt/macros/hourly.sql`); the
   monthly counts, `mart_prediction_error_ranges` computed from them, and `mart_calibration`,
   which no page reads, once a day. The site reads those precomputed tables and keeps each query's
   result from build to build (see "How the site stays fast").
3. **Detail is kept in full for the latest 45 days** (`eugene_bus_reliability/retention.py`).
   Six tables hold one row per prediction, position or message and were 17 of the database's
   22 GB in December 2026. Older days of the three copies of raw messages
   (`rt.prediction_history`, `rt.vehicle_position`, `rt.trip_update`) and of
   `int_positions_along_shape` are removed: the archive has the messages. Older days of
   `fct_prediction_errors` and `fct_countdown_samples` are removed once their month is kept
   as counts (`mart_prediction_error_monthly`, `mart_countdown_monthly`,
   `dbt/macros/monthly.sql`), which is what the site's all-data figures read. The scheduler
   removes a minute's worth after each update and `make status` says how much is left.
   `make replay` loads every day's messages again; retention then removes the old ones again.
4. **The scored dataset (`fct_stop_events`) is the product** and is kept indefinitely;
   at ~37k rows/day it is a few GB a year, and it is what a future public data release would
   export.

## How the site stays fast

- **Each card is its own unit** (`common.section`, Streamlit's parallel fragments). A page's
  script draws the title, the filters and every card's frame; the cards then run their
  queries side by side and fill in as each finishes. A choice made inside a card redraws that
  card only. The site runs at most three queries at a time over all visitors (`DB_CONCURRENCY`),
  so a burst can't slow every query toward the statement timeout.
- **One choice of route and stop per page** (`common.scope_picker`). The three charts about
  a route and a stop (by time of day, predictions, over time) each offer the route buttons
  and the stop list, and all three show the same choice, as they all follow the page's
  period and days. One made in any of them redraws the three, the one it was made in first
  (their sections have keys, and the control's callback names them to `st.rerun`). Every
  route's numbers come in the same kept results as all routes together (the lateness table's
  rows without a stop, today's typical bus, the trend's days, the stop lists), so choosing a
  route on a page that has been drawn asks the database nothing. A stop does: its numbers
  are computed from its own arrivals.
- **Query results outlive the build they came from** (`eugene_bus_reliability/stale_cache.py`).
  Everything read from the analysis changes only when a build lands, so each result is kept
  with the build it was computed from. After a new build the earlier result is still served,
  for up to 40 minutes, while a background thread recomputes the results in use, most
  recently used first (up to 400 per build, plus anything a visitor is looking at). The list
  of queries is saved to disk, so a restarted site recomputes them before anyone asks.
  A period such as "last 30 days" is written relative to today in the SQL itself
  (`common.since_sql`), so the same query answers the same question the next day.
- **The site keeps its own main pages ready** (`app/ready.py`, started by `app/serve.py`, the
  container's command). A result is kept only while someone has asked for it in the last 24
  hours, and after a restart nothing is recomputed until the first visitor arrives, so on a
  quiet site the visitor who waits for the database is often the only one that day. When the
  site starts, and every six hours after, it draws the seven pages in the menu over a
  connection to itself, as a browser would. Their results are then always in use: kept,
  recomputed after every build, and there before the first visitor. The Overview takes the
  server 0.6 s with its results kept and 1.5 s or more without. A pass takes the one
  processor for up to 20 s, so it stays clear of the builds: it waits for a running one to
  finish and four minutes more. Between passes it draws the Overview and one other main
  page every four minutes from the kept results (about a second, next to nothing asked of
  the database): left alone for two hours, the site took 3.1 s on the server for the
  Overview, with no build running, where it took 0.9 s minutes after a pass. An hourly line
  in the log (`keep-warm:`) gives those draws' times and the app's memory.
- **Two queues for the database** (`common._run`). The site runs three queries on the
  analysis tables at a time, and three others: the live feed, the timetable, and the small
  questions every page asks first (is there a newer build, is the feed alive). In one queue,
  a page whose results were all in memory stood empty while its first small question waited
  behind another visitor's slow ones; measured with slow queries of 3 s each, up to 44 s.
- **Live pages ask only when LTD has something new.** A live section checks every 5 seconds
  for a newer message and redraws when there is one (every 30 s); the countdown between
  updates runs in the browser (`app/static/site.js`).
- **Links between pages don't reload the site.** A link in a table or a card is followed the
  way Streamlit follows the browser's Back button (`site.js`), about a second faster than
  loading the app again. One case is followed the ordinary way: Streamlit, told of a new
  address like that, asks the server for the page with the parameters it holds (those of the
  address the site was loaded at, or the last the server wrote), not the link's own. From a
  route's page opened directly, a link to a stop showed the list of stops; from the Overview
  with "Last 7 days" chosen, a link to one route opened the first in the list. `site.js`
  reads what Streamlit holds off its changes to the address and loads the page afresh when
  the link's route or stop differs from it; the chosen period and days go along in the
  address either way. The server writes a parameter only when it changes
  (`common.address_param`), so a visit that began at a plain address keeps the fast way
  until a route or stop is chosen on a page. A link is also followed the ordinary way when
  the connection to the server is down (Streamlit drops the request without a word), and
  when 10 s pass without the server starting on the page; it was 1.5 s, which a busy
  server exceeded, so the click that should have been fast loaded the whole site.
- **The Back button.** A parameter the server writes for a choice made on a page replaces
  the address instead of adding a step to the browser's history (`site.js`): each one was a
  step, and Back went through them with nothing on the page changing. Back to a page that
  had a route or stop chosen loads it afresh when Streamlit holds another, for the reason
  above.
- **The first visit.** Streamlit's front end is about 2 MB compressed before the first
  chart (3.5 MB with the map and table code fetched after it), cached by the browser for a
  year. `app/seo_index.py` puts a loading shell in the HTML (the header and empty cards,
  visible at once) and starts the download of the chart, map and table code early. Pages
  travel over a websocket, compressed (`.streamlit/config.toml`). After the browser has
  connected (0.5 to 0.7 s), most of a first visit is its own work starting Streamlit: with
  the server idle, the title is on screen after 1.6 s and the first chart after 2.4 s in a
  fast browser, 3.0 s and 4.5 s in one half as fast.
- **A section that is waiting says so.** Each section holds its place with a grey box until
  all of it is ready (`common.loading`); after one second the box reads "Loading…", after
  six "Still loading: these numbers are being worked out right now" (`static/site.css`). A
  route's or stop's page nobody has opened in a day asks the database for everything, 1 to
  3 s and more during a build, and a row of pale boxes read as a blank page.
- **Which of placeholder and content shows is marked by a script, not worked out in CSS.**
  `static/hold.js` marks each section (`data-ebw`: wait, rest, show) after every change to
  the page, before the browser draws it, and the styles hide the other; a section with no
  mark shows its content. The styles did it alone with `:has()` until Firefox turned out not
  to apply such a rule again when the placeholder is taken out of the page: content that had
  arrived a moment before the placeholder left stayed invisible for good (12 of the 28
  sections on the six main pages in a test, on a page that reported itself complete), while
  Chrome drew the same page correctly. Every change to the page's styles or scripts is
  checked in three engines (Chrome's, Firefox's, and WebKit, which Safari is built on); the
  browsers' own reports (`static/seen.js`) say which browser each came from and name any
  section whose content is there but can't be seen.
- **A section that fails says so and nothing more** (`common.section_failed`). The visitor
  gets one line in its place ("This part of the page couldn't be loaded just now…"); the
  error and its traceback go to the log after `ERROR section <name>`, and the site's check
  of its own pages counts the line as a failure. An error outside any section gets the same
  where the page stopped (`common.page_failed`, `ERROR page <name>`). Streamlit's default
  put the Python traceback on the page (`client.showErrorDetails`, now "none").
- **After a restart of the database, the kept connections are dead** and each shows it only
  when next used. A query that meets one is asked again on another (`common._went_away`);
  before, the next six queries failed, each as an error on someone's page.
- **When the app isn't answering** (a deploy, a restart). A page being loaded keeps the
  loading screen until the app is back, and says after 8 s that it will appear by itself
  (`app/seo_index.py`); it used to drop the screen after 12 s and leave a white page, under
  Streamlit's "Connection error: Connection failed with status 502" box. A page already
  open stays readable with a line at its foot ("Reconnecting…") in place of that box
  (`site.js`, `site.css`).
- **Back after the connection was lost, the page is asked for again** (`site.js`, `again`).
  Streamlit keeps a visit for two minutes after its connection drops. Past that (a phone
  in a pocket, a laptop asleep), or after the app restarted, the browser reconnects to a
  server that doesn't know the visit, and Streamlit leaves the page as it was with its
  sections dead: a route or a period chosen in one did nothing and the live parts stopped
  updating, without any sign of it. The page is now redrawn in place when the connection
  returns, which also brings its live numbers up to date at once.
- **A route's page, one direction: the predictions are added up beforehand**
  (`mart_prediction_direction_daily`). Adding up the per-stop rows when the page was asked
  for was its slowest question (1 s; 6 s for EmX). Lateness by hour and by stop for one
  direction is still computed from the arrivals when asked (2.5 s for EmX).
- **Caddy hands out the site's files itself** (`eugene_bus_reliability/web_files.py`,
  `Caddyfile`). Streamlit serves its scripts from the Python process that draws the pages,
  and a first visit asks for about 125 of them, then the charts' script, just as its page is
  being drawn: on the server that script took 2 to 5 s to arrive during a visit and 0.5 s
  when the app was idle. The image build compresses each script beforehand (zstd and gzip);
  each time the app starts it copies them and the page to a volume Caddy serves from disk
  (`web_files`). A file Caddy doesn't find there it asks the app for, as before. While the
  app restarts during a deploy, a visitor gets the loading screen from Caddy and the page
  when the app is back. After an update of Streamlit itself, files of the earlier version
  stay 30 days for tabs opened before it.

## Operational risks and their mitigations

- Any of the failures below going unnoticed → the hourly check on GitHub emails when the
  site, the app, the collection, the updates or a page stops, and when the disk reaches 85%
  (`site_check.py`; `docs/deploy.md`, "Checking on it"). It runs on GitHub's machines
  because a check on the server stops with the server. It keeps one piece of state, an open
  issue per problem, so that an outage is one email and a reminder a day, not one an hour.
  GitHub pauses scheduled workflows in a public repository after 60 days without a push;
  the check announces that 15 days ahead, and the owner's own push (`make keep-site-check`)
  is what keeps it going. It does not re-enable itself from a script: GitHub has taken down
  the best-known tool that did that.
- Feed URL or format change → poller logs errors every cycle, the Status page shows fetch
  rate 0 and `make fetch-dump` shows the error lines. Archive continues to hold whatever was
  fetched. Fix the URL in `.env`; nothing else changes.
- Database out of memory or disk → container restarts; on a server, disk is the one to
  watch (the Status page shows database size). Retention above is the fix.
- Duplicate collectors (laptop and server both polling) → harmless for correctness
  (idempotent on header timestamp) but wasteful and confusing; stop one.
- A slow or runaway query from the site → the site connects as a read-only role with a 20 s
  statement timeout (`sql/schema/030_roles.sql`), so it cannot write and cannot hog the
  database.
- Secrets → `.env` only, never in the image (`.dockerignore`) or the repo (`.gitignore`);
  Postgres bound to localhost; on the server, SSH keys only and only ports 22, 80 and 443 open.