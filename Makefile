# Run `make` on its own for the list of commands. `make setup` first; laptop commands
# (load-static, poll-once, report, app, test, lint, format, dbt-*) use the venv it makes, with
# no need to activate it. Commands marked "from the laptop" reach the server over ssh.
-include .env
export

# the project's venv, where there is one (the laptop), comes first, so `make test` and the like
# find ruff, pytest and dbt whether or not it is activated
ifneq ($(wildcard .venv/bin),)
export PATH := $(CURDIR)/.venv/bin:$(PATH)
endif

.DEFAULT_GOAL := help

DBT := DBT_PROFILES_DIR=dbt dbt
HOST_PGPORT := $(or $(POSTGRES_PORT),5432)
TUNNEL_PORT := $(or $(TUNNEL_PORT),55439)
VPS_DIR := $(or $(VPS_DIR),/opt/eugene-bus-reliability)

.PHONY: help setup lock up down reset logs load-static poll-once poll scheduler run migrate check-db replay rebuild fingerprint report dump server-dump server-dbt-build server-full-refresh server-wait-ready wait-ready status server-status server-db-busy server-drop-before server-visitors visitors deploy fetch-dump alert-status keep-site-check alert-test app tunnel test test-all lint format dbt-deps dbt-build dbt-docs

help:             ## list these commands
	@grep -hE '^[a-z-]+:.*## ' $(firstword $(MAKEFILE_LIST)) | awk 'BEGIN {FS = ":.*## "} {printf "  %-17s %s\n", $$1, $$2}'

setup:            ## create .env if missing, and a venv with the dev and app dependencies
	@test -f .env || cp .env.example .env
	python3 -m venv .venv && . .venv/bin/activate && pip install -c constraints.txt -e ".[dev,app]"

lock:             ## re-pin constraints.txt to what is installed in .venv (after a deliberate upgrade)
	@{ echo "# Exact versions of every dependency, known to work together. Regenerate with: make lock"; \
	  .venv/bin/pip freeze --exclude-editable; } > constraints.txt
	@echo "wrote constraints.txt"

up:               ## start Postgres and the throwaway test database (schema is applied on first start)
	docker compose up -d --wait db db_test

down:             ## stop every container, dashboard included (data is kept)
	docker compose --profile web down

reset:            ## stop every container AND delete the database volumes (re-applies sql/schema on next `up`)
	docker compose --profile web down -v

logs:             ## follow the poller and scheduler logs (Ctrl+C stops watching, not them)
	docker compose logs -f --tail=100 poller scheduler

load-static:      ## download the current LTD schedule and load it if new
	python -m eugene_bus_reliability load-static

poll-once:        ## proof of principle: 10 cycles in the foreground, then a report
	python -m eugene_bus_reliability poll --cycles 10
	python -m eugene_bus_reliability report

poll:             ## run the poller continuously in the background (docker)
	docker compose up -d --build poller

scheduler:        ## run the dbt build (every 15 min) and daily maintenance in the background (docker)
	docker compose up -d --build scheduler

run:              ## everything that should run unattended: db, poller, scheduler
	docker compose up -d --build db poller scheduler

check-db:         ## can the owner and the read-only user both log in?
	@docker compose exec -T db psql "postgresql://$(POSTGRES_USER):$(POSTGRES_PASSWORD)@localhost/$(POSTGRES_DB)" -qtAc "select 1" >/dev/null 2>&1 && echo "owner:  ok" || echo "owner:  FAILED (POSTGRES_PASSWORD in .env does not match the database)"
	@docker compose exec -T db psql "postgresql://ltd_reader:$(READER_PASSWORD)@localhost/$(POSTGRES_DB)" -qtAc "select 1" >/dev/null 2>&1 && echo "reader: ok" || echo "reader: FAILED (run make migrate; it sets ltd_reader's password from READER_PASSWORD)"

migrate:          ## apply sql/migrations/*.sql (if any) to both databases, then set the read-only user's password
	@set -e; for f in sql/migrations/*.sql; do \
	  [ -e "$$f" ] || continue; \
	  echo "applying $$f"; \
	  docker compose exec -T db psql -U $(POSTGRES_USER) -d $(POSTGRES_DB) -v ON_ERROR_STOP=1 -q -f - < "$$f"; \
	  if [ -n "$$(docker compose ps -q --status running db_test)" ]; then \
	    docker compose exec -T db_test psql -U $(POSTGRES_USER) -d $(POSTGRES_DB) -v ON_ERROR_STOP=1 -q -f - < "$$f"; \
	  fi; \
	done
	@echo "alter role ltd_reader password :'pw';" | docker compose exec -T db psql -U $(POSTGRES_USER) -d $(POSTGRES_DB) -v ON_ERROR_STOP=1 -q -v pw="$(READER_PASSWORD)"
	@echo "ltd_reader password set from READER_PASSWORD"

replay:           ## store archived feed messages that are missing from the database (idempotent)
	docker compose run --rm --build poller python -m eugene_bus_reliability replay

rebuild:          ## EMPTY the realtime tables and rebuild them from the raw archive (poller paused meanwhile)
	docker compose stop poller
	docker compose run --rm --build poller python -m eugene_bus_reliability replay --rebuild; status=$$?; docker compose start poller; exit $$status

fingerprint:      ## row counts and a hash of the realtime tables; run before and after `make rebuild`, the two must match
	docker compose exec -T db psql -U $(POSTGRES_USER) -d $(POSTGRES_DB) -f - < sql/checks/rt_fingerprint.sql

report:           ## what has been collected so far
	python -m eugene_bus_reliability report

dump:             ## what is needed to diagnose a problem, in dump.txt: pipeline, clocks, every app page; DEEP=1 adds the checks of the data and methods (minutes of heavy reading), RAW=1 raw feed samples
	@echo "collecting pipeline state, then rendering every app page (about a minute)..."
	@python -m eugene_bus_reliability dump $(if $(RAW),--raw) $(if $(DEEP),--deep) > dump.txt 2>&1 || echo "!! dump exited with an error (details above)" >> dump.txt
	@python app/selfcheck.py >> dump.txt 2>&1 || echo "!! app self-check exited with an error (details above)" >> dump.txt
	@echo "wrote $(CURDIR)/dump.txt ($$(wc -l < dump.txt) lines)"

server-dump:      ## on the server (no venv there): the same dump, run inside the containers, plus memory, disk, log errors and what visitors' browsers showed, into dump.txt; DEEP=1 adds the checks of the data and draws every page and every route's page
	@echo "$(if $(DEEP),collecting pipeline state and logs; then checking the data and drawing every page (about ten minutes; the site is slow for visitors meanwhile),collecting pipeline state and logs (about a minute; nothing that slows the site))..."
	@{ docker compose exec -T poller python -m eugene_bus_reliability dump $(if $(RAW),--raw) $(if $(DEEP),--deep) || echo "!! dump exited with an error (details above)"; \
	  echo; echo "== SERVER: load, memory, disk, containers"; uptime; free -h; df -h /; du -sh data/raw; docker system df; \
	  docker compose --profile web ps; docker stats --no-stream; \
	  echo; echo "== LOG LINES with ERROR/WARNING/Traceback/denied (last 300 lines of each service)"; \
	  docker compose --profile web logs --no-color --tail 300 poller scheduler app caddy \
	    | grep -E "ERROR|WARN|Traceback|denied|FATAL" | grep -vE "Done\. PASS=[0-9]+ WARN=0 ERROR=0" | tail -40; \
	  echo "-- the site keeping its main pages ready (app/ready.py), latest lines:"; \
	  docker compose --profile web logs --no-color --tail 5000 app | grep "keep-ready: " | tail -2; \
	  echo "-- and staying warm between those passes (two pages drawn every four minutes), latest lines:"; \
	  docker compose --profile web logs --no-color --tail 5000 app | grep "keep-warm: " | tail -3; \
	  echo "-- kept results recomputed after each update (common.refresh_queries), latest lines:"; \
	  docker compose --profile web logs --no-color --tail 2000 app | grep "query refresher" | tail -3; \
	  echo "-- the site's files put where the web server hands them out (web_files.py), at the last start:"; \
	  docker compose --profile web logs --no-color --tail 5000 app | grep "web files" | tail -1; \
	  echo; echo "== WHAT THE HOURLY CHECK ON GITHUB READS (health.py: /reports/health.json; app/ready.py: /static/health.json)"; \
	  docker compose exec -T scheduler cat /site/reports/health.json || echo "!! the scheduler has not written its report"; \
	  docker compose --profile web exec -T app cat /web/static/health.json || echo "!! the site has not written its pages' report"; \
	  echo; echo "== VISITS, step by step (from the web server's log, newest last)"; \
	  docker compose --profile web exec -T caddy sh -c 'tail -n 40000 /data/access.log' \
	    | docker compose exec -T poller python -m eugene_bus_reliability loads || echo "!! the visits report failed"; \
	  if [ -n "$(DEEP)" ]; then \
	    echo; echo "== SELF-CHECK CONDITIONS (page times below are slower while an update runs)"; \
	    echo "before: $$(docker compose exec -T poller python -m eugene_bus_reliability status | sed -n 3p)"; \
	    docker compose --profile web exec -T app python app/selfcheck.py > /tmp/ebw-selfcheck.txt 2>&1 || echo "!! app self-check exited with an error (details below)"; \
	    echo "after:  $$(docker compose exec -T poller python -m eugene_bus_reliability status | sed -n 3p)"; \
	    echo; cat /tmp/ebw-selfcheck.txt; rm -f /tmp/ebw-selfcheck.txt; \
	  else \
	    echo; echo "== APP SELF-CHECK: not in the quick dump (make fetch-dump DEEP=1 includes it)"; \
	    echo "It draws every page and every route's page from the database with nothing kept: a few"; \
	    echo "minutes during which the site is slow for visitors."; \
	  fi; \
	} > dump.txt 2>&1
	@echo "wrote $(CURDIR)/dump.txt ($$(wc -l < dump.txt) lines)"

server-dbt-build: ## on the server: rebuild the analysis layer now instead of waiting for the next 15-minute build
	docker compose exec -T scheduler python -m eugene_bus_reliability schedule --once

# Recomputing every past day as one job is switched off: see docs/deploy.md, "Recomputing past days".
NO_REBUILD := NOT AVAILABLE, and nothing was changed. This needs every past day recomputed in one job. On 80 days of history that job ran for hours without finishing and stopped the updates (December 2026). See docs/deploy.md, Recomputing past days.

server-full-refresh: ## (switched off) recompute every past day in one job; see docs/deploy.md, "Recomputing past days"
	@echo "$(NO_REBUILD)"; exit 1

server-wait-ready: ## on the server: watch the first update since the scheduler restarted; ends with READY, or says what happened instead (Ctrl+C only stops the watching)
	@docker compose exec -T scheduler python -m eugene_bus_reliability wait-ready

server-pages-check: ## on the server: the site's own check of its seven main pages on the real data, made each time it starts (app/ready.py)
	@line="$$(docker compose --profile web logs --no-color --tail 5000 app 2>/dev/null | grep "keep-ready: " | tail -1 | sed "s/^.*keep-ready: //")"; \
	if [ -z "$$line" ]; then echo "PAGES: not checked yet (the site draws its seven main pages once when it starts; make fetch-dump shows the result)."; \
	else case "$$line" in *FAILED*) echo "PAGES: PROBLEM (the site's own check when it started): $$line"; echo "       Paste this line to Claude.";; \
	  *) echo "PAGES: ok (the site's own check when it started): $$line";; esac; fi

wait-ready:       ## from the laptop: the same watch, on the server (needs VPS_HOST in .env)
	@test -n "$(VPS_HOST)" || { echo "add VPS_HOST=root@<server ip> to .env first"; exit 1; }
	@ssh $(VPS_HOST) 'cd $(VPS_DIR) && make -s server-wait-ready'

server-status:    ## on the server: where things stand on one screen: the last update, what is running now and its step, anything stuck, update times
	@docker compose exec -T poller python -m eugene_bus_reliability status
	@echo "-- server: memory in MB, load, disk"; free -m | sed -n 2,3p; uptime; df -h / | tail -n 1
	@echo "-- containers running (expected: app caddy db poller scheduler): $$(docker compose --profile web ps --services --status running 2>/dev/null | sort | tr '\n' ' ')"

status:           ## from the laptop: the same screen, from the server (needs VPS_HOST in .env); reads only, changes nothing
	@test -n "$(VPS_HOST)" || { echo "add VPS_HOST=root@<server ip> to .env first"; exit 1; }
	@ssh $(VPS_HOST) 'cd $(VPS_DIR) && make -s server-status'

server-db-busy:   ## on the server: what the database is doing right now (anything running longer than 5 seconds)
	@docker compose exec -T db psql -U $(POSTGRES_USER) -d $(POSTGRES_DB) -P pager=off -c "select pid, usename as login, now() - query_start as running_for, state, wait_event_type as waiting_on, left(regexp_replace(query, '\\s+', ' ', 'g'), 90) as query from pg_stat_activity where state <> 'idle' and pid <> pg_backend_pid() and now() - query_start > interval '5 seconds' order by query_start"

server-drop-before: ## (switched off) DELETE everything collected before BEFORE=YYYY-MM-DD (Eugene time); see docs/deploy.md, "Recomputing past days"
	@echo "$(NO_REBUILD)"; exit 1
	@test -n "$(BEFORE)" || { echo "usage: make server-drop-before BEFORE=YYYY-MM-DD"; exit 1; }
	@cut=$$(TZ=America/Los_Angeles date -d "$(BEFORE) 00:00" +%s) && cd data/raw && \
	  find . -name '*.pb.gz' | awk -F/ -v cut=$$cut '{n=$$NF; sub(/[.]pb[.]gz$$/, "", n); if (n + 0 < cut) print}' | \
	  while read -r f; do mkdir -p "../raw-before-$(BEFORE)/$$(dirname "$$f")" && mv "$$f" "../raw-before-$(BEFORE)/$$f"; done; \
	  find . -mindepth 1 -type d -empty -delete
	@echo "raw files from before $(BEFORE) moved to data/raw-before-$(BEFORE) ($$(find data/raw-before-$(BEFORE) -name '*.pb.gz' | wc -l) files)"
	docker compose exec -T db psql -U $(POSTGRES_USER) -d $(POSTGRES_DB) -v before=$(BEFORE) -f - < sql/maintenance/drop_before.sql
	@echo; echo "waiting for the analysis to be rebuilt without those days..."; $(MAKE) -s server-wait-ready

server-visitors:  ## on the server: the visitor report, laid out like WordPress stats (text here; the page with the charts in visitors.html)
	@docker compose --profile web exec -T caddy sh -c 'for f in /data/access*.log*; do [ -e "$$f" ] || continue; case "$$f" in *.gz) gunzip -c "$$f";; *) cat "$$f";; esac; done' \
	  | docker compose exec -T poller python -m eugene_bus_reliability visitors --log --html /tmp/visitors.html
	@docker compose cp poller:/tmp/visitors.html visitors.html >/dev/null

visitors:         ## from the laptop: the visitor report, laid out like WordPress stats; its charts in visitors.html here (needs VPS_HOST in .env)
	@test -n "$(VPS_HOST)" || { echo "add VPS_HOST=root@<server ip> to .env first"; exit 1; }
	@ssh $(VPS_HOST) 'cd $(VPS_DIR) && make -s server-visitors'
	@scp -q $(VPS_HOST):$(VPS_DIR)/visitors.html visitors.html
	@echo; echo "charts: visitors.html here (on Windows: explorer.exe visitors.html)"

deploy:           ## from the laptop: bring the server up to date with GitHub, apply migrations, have Caddy check its Caddyfile, restart what changed, delete replaced images and old build cache, then watch the first update on the new code and show the site's own check of its main pages (needs VPS_HOST in .env)
	@test -n "$(VPS_HOST)" || { echo "add VPS_HOST=root@<server ip> to .env first"; exit 1; }
	@test -z "$$(git status --porcelain)" || { echo "you have unsaved changes here: commit and push them first"; exit 1; }
	@git fetch -q && test "$$(git rev-parse HEAD)" = "$$(git rev-parse @{u})" || { echo "this laptop and GitHub differ: git push (or git pull) first"; exit 1; }
	ssh $(VPS_HOST) 'cd $(VPS_DIR) && git pull --ff-only && docker compose up -d --wait db && make migrate && { docker compose --profile web run --rm --no-deps -T caddy caddy adapt --config /etc/caddy/Caddyfile --adapter caddyfile > /dev/null || { echo "STOPPED: Caddy does not accept the new Caddyfile (its message is above). Nothing was rebuilt or restarted: the site runs on as before."; exit 1; }; } && docker compose --profile web up -d --build db poller scheduler app caddy && docker compose --profile web restart caddy && docker image prune -f && docker builder prune -f --filter until=24h && docker compose --profile web ps && echo && { make -s server-wait-ready; ready=$$?; make -s server-pages-check; exit $$ready; }'

fetch-dump:       ## from the laptop: make the server's dump and copy it here as dump.txt (needs VPS_HOST in .env): about a minute, nothing that slows the site; DEEP=1 adds the checks of the data and methods and draws every page and every route's page: about ten minutes, and the site is slow meanwhile
	@test -n "$(VPS_HOST)" || { echo "add VPS_HOST=root@<server ip> to .env first"; exit 1; }
	ssh $(VPS_HOST) 'cd $(VPS_DIR) && make server-dump$(if $(DEEP), DEEP=1)'
	scp -q $(VPS_HOST):$(VPS_DIR)/dump.txt dump.txt
	@echo "copied the server's dump to $(CURDIR)/dump.txt ($$(wc -l < dump.txt) lines)"

alert-status:     ## from the laptop: the hourly check on GitHub that emails when the site stops: what it finds right now, its latest runs there, any alert that is open; reads only
	@python3 -m eugene_bus_reliability.site_check status

keep-site-check:  ## from the laptop: an empty commit, pushed. GitHub switches the hourly check off after 60 days without a push; the check emails 15 days before
	git commit --allow-empty -m "Keep the hourly site check running" && git push

alert-test:       ## from the laptop: have the hourly check send its email once, to see that it arrives (an empty commit, pushed). GitHub emails within a few minutes; the next hourly run takes the alert back
	git commit --allow-empty -m "Test the hourly site check's email" && git push
	@echo "Pushed. Within a few minutes GitHub emails you: Run failed: Site check. The check closes its test alert by itself within the hour; make alert-status shows it meanwhile."

app:              ## local dashboard at http://localhost:8501 (Ctrl+C to stop)
	streamlit run app/streamlit_app.py

tunnel:           ## from the laptop: forward the server's database to localhost:55439 (leave running; see docs/deploy.md)
	@test -n "$(VPS_HOST)" || { echo "add VPS_HOST=root@<server ip> to .env first"; exit 1; }
	ssh -N -L $(TUNNEL_PORT):127.0.0.1:$(HOST_PGPORT) $(VPS_HOST)

test:             ## unit tests only (no database)
	pytest -q -m "not integration"

test-all:         ## unit + integration tests (needs `make up`; uses TEST_DATABASE_URL, never DATABASE_URL)
	pytest -q

lint:             ## the same checks CI runs: lint rules and formatting
	ruff check . && ruff format --check .

format:           ## apply the safe lint fixes and the standard formatting
	ruff check --fix . && ruff format .

dbt-deps:         ## install dbt's package (dbt_utils) into dbt/dbt_packages
	$(DBT) deps --project-dir dbt

dbt-build:        ## on the laptop: build the analysis layer (observed arrivals, reliability marts) and run its tests
	PGHOST=localhost PGPORT=$(HOST_PGPORT) $(DBT) build --project-dir dbt

dbt-docs:         ## generate and serve dbt's documentation site with the lineage graph
	PGHOST=localhost PGPORT=$(HOST_PGPORT) $(DBT) docs generate --project-dir dbt && $(DBT) docs serve --project-dir dbt