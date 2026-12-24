# Running it on a server

How eugenebuswatch.com runs: one small Linux server running the same `docker compose`
file as a laptop, with Caddy in front for HTTPS. The code reaches the server from GitHub,
and every later update is one command from the laptop: `make deploy`.

Two terminals appear below. **Laptop** means the project folder on your own computer, with
the venv active. **Server** means a shell on the server, opened with `ssh root@<server ip>`.

## 1. The server

**Provider.** A DigitalOcean droplet, Ubuntu 24.04, 2 GB RAM (the dbt build needs the
headroom; 1 GB is too small), any region. Add your laptop's SSH public key
(`~/.ssh/id_ed25519.pub`; `ssh-keygen -t ed25519` makes one) when creating it, so the
server accepts keys only and never passwords.

**Software and firewall** (server):

```bash
apt update && apt install -y git make unattended-upgrades
curl -fsSL https://get.docker.com | sh
ufw allow OpenSSH && ufw allow 80 && ufw allow 443 && ufw --force enable
```

**Code and settings** (server):

```bash
git clone https://github.com/blemberger/eugene-bus-reliability.git /opt/eugene-bus-reliability
cd /opt/eugene-bus-reliability
cp .env.example .env
nano .env    # new passwords (openssl rand -hex 24), the same POSTGRES_PASSWORD inside both URLs
```

## 2. Start collecting (server)

```bash
make up && make migrate && make run
docker compose ps        # db, db_test, poller, scheduler: all Up
make logs                # watch a few poll cycles, then Ctrl+C
```

`make migrate` sets the read-only site user's password from `READER_PASSWORD`. The
scheduler loads LTD's schedule at startup and then builds the analysis every 15 minutes.

## 3. The site on its own domain

1. **DNS.** At the domain's DNS host, add two A records pointing at the server's IP: one
   for the bare name (`eugenebuswatch.com`) and one for `www`.
2. **Site address** (server): in `.env`, the names separated by a space, no quotes:

   ```
   SITE_ADDRESS=eugenebuswatch.com www.eugenebuswatch.com
   ```

3. **Start the site** (server): `docker compose --profile web up -d --build`

Caddy gets and renews the HTTPS certificates itself once DNS points at the server, and
sends the `www` name to the bare one. Before DNS exists, `SITE_ADDRESS=:80` serves plain
HTTP on the server's IP. The site connects as the read-only database user, so nothing on
it can change data.

**Plain pages for search engines.** The site is drawn by JavaScript, which search engines
and AI answer engines mostly don't run. So the scheduler also writes a plain HTML page for
every route and stop (`/reports/`), a `sitemap.xml` and a `robots.txt`, after an analysis
build at most every 6 hours (`eugene_bus_reliability/static_site.py`); Caddy serves them as
files. To write them now (server): `docker compose exec scheduler python -m
eugene_bus_reliability static-site`. Once, tell Google about the sitemap: in Google Search
Console, add the domain, then Sitemaps → `https://eugenebuswatch.com/sitemap.xml` (Bing
Webmaster Tools can import it from Google's).

## 4. Updating the server after a code change

Once, on the laptop, add the server to `.env`: `VPS_HOST=root@<server ip>`. Then, after
committing and pushing a change (laptop):

```bash
make deploy
```

It checks that the laptop matches GitHub, then on the server: pulls the code, applies any
new migrations, has Caddy check the `Caddyfile` (one it doesn't accept stops the deploy
there, with the site running on as before), rebuilds and restarts what changed, and
restarts Caddy (which reads the file again only when it starts). The database and
the raw archive are untouched. Model changes take effect at the next 15-minute update, or
immediately with `make server-dbt-build` run on the server. Every update recomputes today's
service day, and yesterday's until about 6 am, and nothing older. `make deploy` then watches the first update on the new
code, naming the step in progress once a minute, and ends with `READY` or with a line saying
what happened instead. Ctrl+C stops only the watching, never the update.

### Recomputing past days

A deploy never recomputes past days. Until December 2026 any change to a file under `dbt/`
made the next build recompute all of them as one job (`dbt build --full-refresh`). That took
17 to 37 minutes in October. On 80 days of history the step that builds `fct_stop_events` ran
for 7.5 hours without finishing: Postgres expected 1 row where there were 2.7 million and
re-read the bus positions once per row. The job was cut off at its 3-hour limit and retried,
the database query of each cut-off attempt kept running and blocked the next, and the site
showed 9-hour-old numbers until the job was stopped by hand.

So a change to how a number is calculated now applies from the day it is deployed, and
earlier days keep the old calculation until they are recomputed. `make server-full-refresh`
and `make server-drop-before` (which relied on that job) are switched off. Recomputing history
needs a command that works through it a few service days at a time, the size of query every
update already runs; it has not been written yet.

Days older than the 45 kept in full (`docs/design.md`, "Data growth and retention") can't be
recomputed from the database at all: their predictions and positions are in the raw archive
only, and their prediction errors are kept as monthly counts.

## 5. Checking on it

- **An email when something stops.** Once an hour GitHub looks at the site from outside
  (`.github/workflows/site-check.yml`, `eugene_bus_reliability/site_check.py`) and emails
  you, as it does when the tests fail, when: the site or the app does not answer; bus
  positions have not been stored for 30 minutes; no update has finished for 90 minutes, or
  the last three ended with errors; a page has failed the site's own check for half an
  hour; the disk is 85% full. The server says how it is doing in two small files the check
  reads: `/reports/health.json` (the scheduler, every 2 minutes: `health.py`) and
  `/static/health.json` (the site's check of its pages: `app/ready.py`).
  One email per problem, not one an hour: the first failing run opens an issue in the
  repository, which is how the check remembers that it has told you. It emails again after
  a day while the problem lasts (after a week for the disk), at once if something else goes
  wrong, and closes the issue when all is fine again.
- **GitHub switches that check off after 60 days without a push** to the repository, and
  says little or nothing first. The check emails you 15 days before; `make keep-site-check`
  (an empty commit, pushed) then keeps it running, as any other push does.
- **Laptop:** `make alert-status` shows what the check finds right now, its latest runs on
  GitHub and what the newest said, and any alert that is open. It only reads.
  `make alert-test` has the check send its email once, to see that it arrives: it pushes an
  empty commit, GitHub emails "Run failed: Site check" within a few minutes, and the next
  hourly run closes the test alert.
- **Laptop:** `make status` shows where things stand on one screen: when the last update
  finished and whether it had errors, whether one is running now and how long its current
  step has taken against that step's usual time, any database query running over 20 minutes,
  when bus positions last arrived, and how long updates take now against the week before. It
  only reads. Start here when something seems off.
- **Laptop:** `make fetch-dump` builds a diagnostic snapshot on the server (collection
  health, outages, the updates, visits step by step, what visitors' browsers showed, memory,
  disk, log errors) and copies it to `dump.txt`: about a minute, and nothing in it slows the
  site. `make fetch-dump DEEP=1` adds the checks of the data and the methods (how arrivals
  are timed, the predictions, stop names and order) and draws every page and every route's
  page from the database: about ten minutes during which the site is slow for visitors, so
  it is for after a change to the analysis or to a page.
- **What visitors' browsers showed.** Each page view reports itself once
  (`app/static/seen.js`, in the page; `/seen` in the `Caddyfile`): when its title was on
  screen and when every section had its content, or that 30 s passed or the visitor left
  first, and any section left empty or with its content there but not visible, error box or
  file that failed to load. The dump lists them under "WHAT VISITORS' BROWSERS SHOWED",
  problems first, each with the browser it came from (Firefox 146, Chrome 143, ...) and a
  count of reports and problems per browser: a page one browser draws right, another can
  leave blank. The page's address and times only; no cookie, nothing about the visitor.
- **The site checks its own main pages** each time it starts and every six hours
  (`app/ready.py`): it draws the seven pages in the menu on the real data, and a page with an
  error box or a section that failed is named in its log line. `make deploy` ends with that
  line (`PAGES: ok ...`). In between it draws two of them every four minutes to stay ready;
  a failure there is a `keep-warm: ... FAILED` line at once, and once an hour a `keep-warm:`
  line gives the draws' times and the app's memory (`make fetch-dump` shows the latest).
- **A section or a page that failed** shows visitors one line in its place; the error is in
  the app's log after `ERROR section <name> failed` or `ERROR page <name> failed`, with its
  traceback, and in the dump's log lines.
- **Google Analytics** is the site's traffic measure: the outside, standard one, the same your
  other sites can report to. Once, create a Google Analytics property for the site with a web
  data stream for its address, and put the stream's measurement id in the server's `.env`
  (`GA_MEASUREMENT_ID=G-...`); then `make deploy`. Every page of the site and the plain report
  pages load it from then on. Google Analytics sets its own cookies.
- **Laptop:** `make visitors` is the site's own count, laid out like WordPress stats, for detail
  Google Analytics doesn't break out (the stops and routes people open, how long pages take to
  draw). It prints the text version and copies the page with the charts to `visitors.html`
  (open it from WSL with `explorer.exe visitors.html`). The site stores the time, the page,
  phone or computer, a random id per browser tab, and a visitor code: the browser's internet
  address and type mixed with a random value that changes every day and is deleted the next
  day, so the code can't be traced back to the address, which is never stored. To leave your
  own browsing out of both counts, open the site once with `?dont_count_me` at the end of the
  address on each browser and phone you use; that browser then keeps a cookie saying so.
- **Site:** the Status page shows what came in during the last few minutes and when the
  analysis last ran.
- **Server:** `make server-db-busy` lists anything the database has been running for more
  than 5 seconds. Closing a terminal (or Ctrl+C on `ssh`) does not stop a query already
  running on the server; this shows it, and its `pid` stops it with
  `select pg_terminate_backend(<pid>)`.

## 6. Backups

- **Raw archive.** It can rebuild every realtime table (`make rebuild`). From the laptop,
  now and then: `rsync -avz root@<server ip>:/opt/eugene-bus-reliability/data/raw/ data/raw/`
- **Whole server.** DigitalOcean's weekly backups (droplet → Backups) cover the database too.

## 7. Looking at the server's database from the laptop

The database isn't reachable from the internet. An SSH tunnel makes it appear on the
laptop at port 55439 (laptop, leave it running):

```bash
make tunnel
```

Then, in a second laptop terminal, run the site against it, using the server's
`READER_PASSWORD`:

```bash
make app DATABASE_URL=postgresql://ltd_reader:<server READER_PASSWORD>@localhost:55439/ltd
```