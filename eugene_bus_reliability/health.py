"""The server's own account of how it is doing, in a small file anyone may read.

`make status` and the dump tell a person how things stand when that person asks. When the
collection, the updates or the disk went wrong while nobody was asking, nothing said so. A
check on GitHub now asks once an hour (.github/workflows/site-check.yml, site_check.py) and
emails when something is wrong. From outside it can see whether the site answers; the rest
it reads here. The scheduler writes this file every two minutes, in a thread of its own (an
update keeps its main loop busy for minutes), to the folder Caddy serves the plain report
pages from, so it is at /reports/health.json with nothing to change in the web server. It
holds ages and counts, nothing private. The site's own check of its pages writes a file of
the same kind (app/ready.py, /static/health.json).
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import threading
import time
from datetime import UTC, datetime
from pathlib import Path

import psycopg

from eugene_bus_reliability import static_site

log = logging.getLogger(__name__)

FILE = "reports/health.json"  # under STATIC_SITE_DIR
EVERY_S = 120


def facts(conn: psycopg.Connection) -> dict:
    """What the check judges (site_check.judge_data), read with four small questions:
    positions_age_s        seconds since bus positions were last stored (the collector)
    update_finished_age_s  seconds since an update of the analysis last finished
    update_errors_in_a_row how many of the latest finished updates, counted back from the
                           newest, ended with errors
    update_running_s       seconds an update has been running for, if one is running now
    update_full            and whether that one recomputes every day (hours, on purpose)
    db_gb                  the database's size
    None where there is nothing to say yet (a new database)."""
    d: dict = {}
    row = conn.execute(
        "select extract(epoch from now() - max(fetched_at)) from rt.fetch "
        "where feed = 'vehicle_positions'"
    ).fetchone()
    d["positions_age_s"] = round(float(row[0])) if row and row[0] is not None else None
    d["update_finished_age_s"] = d["update_running_s"] = None
    d["update_errors_in_a_row"] = 0
    d["update_full"] = False
    has_log = conn.execute("select to_regclass('analytics.build_log') is not null").fetchone()[0]
    if has_log:
        latest = conn.execute(
            "select extract(epoch from now() - finished_at), coalesce(n_errors, 0) "
            "from analytics.build_log where finished_at is not null "
            "order by finished_at desc limit 5"
        ).fetchall()
        if latest:
            d["update_finished_age_s"] = round(float(latest[0][0]))
            for _, errors in latest:
                if not errors:
                    break
                d["update_errors_in_a_row"] += 1
        # running: started after the last one that finished, and dbt is connected (an update
        # that was cut off leaves its row unfinished: status.running_update)
        running = conn.execute(
            """select extract(epoch from now() - b.started_at), coalesce(b.full_refresh, false)
               from analytics.build_log b
               where b.finished_at is null
                 and b.started_at >= coalesce((select max(started_at) from analytics.build_log), b.started_at)
                 and exists (select 1 from pg_stat_activity
                             where application_name = 'dbt' and pid <> pg_backend_pid())
               order by b.started_at desc limit 1"""
        ).fetchone()
        if running:
            d["update_running_s"] = round(float(running[0]))
            d["update_full"] = bool(running[1])
    size = conn.execute("select pg_database_size(current_database())").fetchone()[0]
    d["db_gb"] = round(size / 1024**3, 1)
    return d


def disk(path: Path) -> dict:
    """How full the disk under `path` is. In the scheduler's container that folder is a
    Docker volume on the server's one disk, so these are the server's figures."""
    usage = shutil.disk_usage(path)
    return {
        "disk_used_pct": round(100 * (usage.total - usage.free) / usage.total, 1),
        "disk_free_gb": round(usage.free / 1024**3, 1),
    }


def gather(database_url: str, folder: Path) -> dict:
    """The whole file. A database that can't be asked is itself a finding, and the file is
    still written, so the check can tell that from a scheduler that has stopped."""
    d: dict = {"written": datetime.now(tz=UTC).isoformat(timespec="seconds"), "database": "ok"}
    try:
        with psycopg.connect(database_url, connect_timeout=5) as conn:
            d.update(facts(conn))
    except psycopg.Error as exc:
        d["database"] = f"unreachable: {type(exc).__name__}"
    try:
        d.update(disk(folder))
    except OSError:
        pass
    return d


def write(target: Path, data: dict) -> None:
    """Write so that a reader gets the old file or the new one, never half of it."""
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(target.name + ".part")
    tmp.write_text(json.dumps(data) + "\n")
    os.replace(tmp, target)


def keep_writing(database_url: str, folder: Path | None = None, every: float = EVERY_S) -> None:
    """Forever: write the file, wait. Never ends on an error (one line in the log for the
    first of a run of failures)."""
    folder = folder or static_site.out_dir()
    failing = False
    while True:
        try:
            write(folder / FILE, gather(database_url, folder))
            failing = False
        except Exception as exc:  # noqa: BLE001 — the thread must not end
            if not failing:
                log.exception("writing %s failed: %r", FILE, exc)
            failing = True
        time.sleep(every)


def start(database_url: str) -> threading.Thread:
    thread = threading.Thread(target=keep_writing, args=(database_url,), name="health", daemon=True)
    thread.start()
    return thread
