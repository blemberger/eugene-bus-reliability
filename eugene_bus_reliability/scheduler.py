"""Lightweight scheduler: keeps the analysis layer fresh without human hands.

Runs forever in its own container (docker compose service `scheduler`):
  * every 15 min — `dbt build` (observed arrivals, marts, tests), then
                   `dbt source freshness` (logs a warning if collection has stalled);
                   DBT_BUILD_EVERY_MINUTES changes the interval. Most models recompute only
                   the service days that are not final (dbt/macros/incremental.sql;
                   final_before below). The scheduler
                   never recomputes past days on its own: on 80 days of history that is hours
                   of work, and a deploy once started it without anyone asking
  * after a build, at most every 6 h — the plain report pages for search engines
                   (static_site.py), written to STATIC_SITE_DIR for Caddy to serve
  * after a build — remove a minute's worth of detail older than the days kept in full
                   (retention.py)
  * every day    — reload the static schedule if LTD published a new one,
                   and move stale predictions from rt.prediction_current to history
  * every 2 min  — say how the collection, the updates and the disk are doing, in a file the
                   hourly check on GitHub reads (health.py), from a thread of its own
A loop that checks the clock is all this workload needs; the jobs are plain
functions, so moving them to cron or an orchestrator changes only what calls them.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import subprocess
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import psycopg

from eugene_bus_reliability import gtfs_static, health, retention, static_site, status
from eugene_bus_reliability.config import Settings

log = logging.getLogger(__name__)

DBT_DIR = Path(os.environ.get("DBT_PROJECT_DIR", "/app/dbt"))
MAINTENANCE_SQL = Path(
    os.environ.get("MAINTENANCE_SQL", "/app/sql/maintenance/close_out_stale_predictions.sql")
)


# An ordinary update takes 5 to 15 minutes; the first build of a new database computes every day.
BUILD_TIMEOUT_S = 3600 * 3

# Every dbt connection asks Postgres to check, every 10 seconds, that dbt is still there, and to
# cancel the query when it is not. Without this a query outlives a dbt that was cut off (the
# timeout below, a container restart): it runs on for hours and blocks the builds after it.
ORPHAN_GUARD = "-c client_connection_check_interval=10s"

# No helper processes for dbt's queries: on the server's one CPU they share the same time the
# query would have had, and take it from the site's queries while an update runs.
ONE_CPU = "-c max_parallel_workers_per_gather=0"


def _dbt(args: list[str], timeout: int) -> subprocess.CompletedProcess:
    env = {
        **os.environ,
        "DBT_PROFILES_DIR": str(DBT_DIR),
        "PGOPTIONS": f"{os.environ.get('PGOPTIONS', '')} {ORPHAN_GUARD} {ONE_CPU}".strip(),
    }
    cmd = ["dbt", *args, "--project-dir", str(DBT_DIR), "--no-use-colors"]
    return subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=timeout)


def analysis_code_version() -> str:
    """A fingerprint of the dbt models, macros, tests and project file. It tells a failure of
    the code now deployed from an earlier version's (record_failure, wait_ready)."""
    h = hashlib.sha256()
    files = [DBT_DIR / "dbt_project.yml"] + [
        p
        for d in ("models", "macros", "tests")
        for p in sorted((DBT_DIR / d).rglob("*"))
        if p.is_file()
    ]
    for p in files:
        h.update(str(p.relative_to(DBT_DIR)).encode() + b"\0" + p.read_bytes() + b"\0")
    return h.hexdigest()[:16]


def models_built_ok() -> bool:
    """Did every model of the last dbt invocation build? (A failing test doesn't count.)"""
    try:
        results = json.loads((DBT_DIR / "target" / "run_results.json").read_text())["results"]
    except (OSError, ValueError, KeyError):
        return False
    return not any(
        r["unique_id"].startswith("model.") and r["status"] != "success" for r in results
    )


def record_failure(settings: Settings, full: bool, version: str, message: str) -> None:
    """Note a build that failed, in the database, so `wait-ready` can say so (and why) at once.
    A build that fails while dbt reads the project (a compilation error) never reaches dbt's
    own build_log, so without this the wait could only keep saying "waiting to start"."""
    try:
        with psycopg.connect(settings.database_url) as conn:
            conn.execute("create schema if not exists analytics")
            conn.execute(
                "create table if not exists analytics.build_failure "
                "(failed_at timestamptz, full_refresh boolean, version text, message text)"
            )
            conn.execute(
                "insert into analytics.build_failure (failed_at, full_refresh, version, message) "
                "values (now(), %s, %s, %s)",
                (full, version, message),
            )
    except psycopg.Error:
        log.exception("could not record the failed build")


def final_before(settings: Settings) -> str | None:
    """The first service day that is not final yet, as YYYY-MM-DD (dbt/macros/incremental.sql
    recomputes from that day on): the service day that was current 3 hours before the last
    update without errors started. A service day runs to 3 am Eugene time, so that is the date
    6 hours before that update's start. None when no update has finished without errors, or
    the log can't be read: the build then recomputes the latest two service days."""
    try:
        with psycopg.connect(settings.database_url, connect_timeout=5) as conn:
            row = conn.execute(
                "select ((max(started_at) at time zone 'America/Los_Angeles') "
                "        - interval '6 hours')::date "
                "from analytics.build_log "
                "where finished_at is not null and n_errors = 0 "
                "  and not coalesce(full_refresh, false)"
            ).fetchone()
    except psycopg.Error:
        return None
    return row[0].isoformat() if row and row[0] else None


def run_dbt_build(settings: Settings) -> bool:
    """One update: `dbt build`. Never `--full-refresh`: past days are not recomputed here
    (on a new database the tables don't exist yet, so a plain build computes every day)."""
    version = analysis_code_version()
    args = ["build"]
    final = final_before(settings)
    if final:
        args += ["--vars", json.dumps({"final_before": final})]
    log.info(
        "dbt build starting (%s)",
        f"days before {final} are final" if final else "recomputing the latest two service days",
    )
    try:
        result = _dbt(args, timeout=BUILD_TIMEOUT_S)
    except subprocess.TimeoutExpired:
        minutes = BUILD_TIMEOUT_S // 60
        log.error(
            "dbt build CUT OFF after %d minutes without finishing; its database queries are "
            "cancelled within seconds. The next build starts on schedule.",
            minutes,
        )
        record_failure(
            settings, False, version, f"cut off after {minutes} minutes without finishing"
        )
        return False
    tail = "\n".join(result.stdout.splitlines()[-15:])
    if result.returncode == 0:
        log.info("dbt build finished\n%s", tail)
    else:
        log.error(
            "dbt build FAILED (exit %s)\n%s\n%s", result.returncode, tail, result.stderr[-2000:]
        )
        record_failure(settings, False, version, (tail + "\n" + result.stderr[-1000:]).strip())
    return models_built_ok()


def scheduler_started() -> datetime | None:
    """When this container's first process started (None where /proc can't say)."""
    try:
        ticks = int(Path("/proc/1/stat").read_text().rsplit(")", 1)[1].split()[19])
        boot = next(
            int(line.split()[1])
            for line in Path("/proc/stat").read_text().splitlines()
            if line.startswith("btime ")
        )
        return datetime.fromtimestamp(boot + ticks / os.sysconf("SC_CLK_TCK"), tz=UTC)
    except (OSError, ValueError, IndexError, StopIteration):
        return None


def wait_ready(
    settings: Settings,
    timeout_minutes: int = 45,
    poll_seconds: int = 15,
    since: datetime | None = None,
) -> int:
    """Watch the first update the scheduler runs after it (re)started (`since`: when that was),
    which is the first one on newly deployed code. Prints one line a minute naming the step in
    progress, and always ends with a line in capitals that says what state things are in:
    READY (returns 0), FAILED, STILL RUNNING or NO UPDATE HAS STARTED (1). It only watches:
    Ctrl+C, or its own time limit, never stops the update itself."""
    since = since or scheduler_started() or datetime.now(tz=UTC)
    version = analysis_code_version()
    began = datetime.now(tz=UTC)
    last_print = None
    while True:
        done = running = crashed = usual = None
        with psycopg.connect(settings.database_url) as conn:
            if status._has(conn, "analytics.build_log"):
                done = conn.execute(
                    """select finished_at, coalesce(n_errors, 0),
                              extract(epoch from finished_at - started_at) / 60.0
                       from analytics.build_log
                       where started_at >= %s and finished_at is not null
                       order by started_at limit 1""",
                    (since,),
                ).fetchone()
                running = status.running_update(conn)
                usual = status.usual_minutes(conn)
            if status._has(conn, "analytics.build_failure"):
                # a failure of this very code (an earlier version's failures don't count)
                crashed = conn.execute(
                    """select failed_at, message from analytics.build_failure
                       where version = %s and failed_at >= %s order by failed_at desc limit 1""",
                    (version, since),
                ).fetchone()
        now = datetime.now(tz=UTC)
        if last_print is None:
            typical = (
                f"; updates usually take {usual[0]:.0f} to {usual[1]:.0f} min" if usual else ""
            )
            print(
                f"watching the first update since the scheduler started at {status.clock(since)}"
                f"{typical} (Ctrl+C stops only this watching)",
                flush=True,
            )
        if done and not done[1]:
            print(
                f"READY: that update finished at {status.clock(done[0])} ({done[2]:.1f} min, 0 errors). "
                "Updates now run every 15 minutes on their own; nothing else is running.",
                flush=True,
            )
            return 0
        if done:
            print(
                f"FAILED: that update finished at {status.clock(done[0])} with {done[1]} error(s). The "
                "scheduler keeps running and tries again every 15 minutes. Run make status and "
                "paste its output to Claude.",
                flush=True,
            )
            return 1
        if crashed and not running:
            print(
                f"FAILED: the update at {status.clock(crashed[0])} stopped with an error before it "
                "could run (it retries every 15 minutes, failing the same way until the code is "
                "fixed):",
                flush=True,
            )
            lines = [ln for ln in crashed[1].splitlines() if ln.strip()]
            print("\n".join("   " + ln for ln in lines[-8:]), flush=True)
            return 1
        if running:
            mins = int((now - running["started_at"]).total_seconds() // 60)
            progress = (
                f"update running: {mins} min so far; step in progress: "
                f"{status.describe_steps(running['steps'])}"
            )
        else:
            progress = "the scheduler is starting up (its daily jobs run before the update)"
        if (now - began).total_seconds() > timeout_minutes * 60:
            if running:
                print(
                    f"STILL RUNNING after {timeout_minutes} minutes of watching ({progress}). Only "
                    "the watching stops here: the update carries on on the server. make status "
                    "shows where it is.",
                    flush=True,
                )
            else:
                print(
                    f"NO UPDATE HAS STARTED after {timeout_minutes} minutes of watching. Run make "
                    "status and paste its output to Claude.",
                    flush=True,
                )
            return 1
        if last_print is None or (now - last_print).total_seconds() >= 60:
            last_print = now
            print(progress, flush=True)
        time.sleep(poll_seconds)


FRESHNESS_TIMEOUT_S = 300


def run_source_freshness(settings: Settings) -> None:
    try:
        result = _dbt(["source", "freshness"], timeout=FRESHNESS_TIMEOUT_S)
    except subprocess.TimeoutExpired:
        # (a busy database: the check itself reads one small table)
        log.error(
            "source freshness check CUT OFF after %d minutes without an answer; the next "
            "update checks again",
            FRESHNESS_TIMEOUT_S // 60,
        )
        return
    lines = [ln for ln in result.stdout.splitlines() if "freshness of" in ln]
    if result.returncode != 0 and not lines:
        # dbt didn't get as far as checking (the same error as the build, usually)
        log.error("source freshness could not run: dbt stopped before checking (see the build)")
    elif result.returncode != 0:
        log.error("source freshness ERROR: collection has stalled\n%s", "\n".join(lines))
    elif any("WARN" in ln for ln in lines):
        log.warning("source freshness WARN: collection is falling behind\n%s", "\n".join(lines))
    else:
        log.info("source freshness ok")


def run_daily(settings: Settings) -> None:
    with psycopg.connect(settings.database_url) as conn:
        log.info("checking for a new static schedule")
        gtfs_static.load_from_url(conn, settings.gtfs_static_url)
        conn.commit()
        if not MAINTENANCE_SQL.exists():
            log.warning("maintenance SQL not found at %s; skipped", MAINTENANCE_SQL)
            return
        conn.execute(MAINTENANCE_SQL.read_text())
        conn.commit()
        log.info("stale predictions moved to history")


def main(settings: Settings, daily_hour_utc: int = 10) -> None:
    """dbt build every DBT_BUILD_EVERY_MINUTES (default 15); daily jobs at startup and at
    daily_hour_utc (10 UTC = 3 am Pacific)."""
    every = timedelta(minutes=int(os.environ.get("DBT_BUILD_EVERY_MINUTES", "15")))
    last_build: datetime | None = None
    last_daily: datetime | None = None
    last_pages: datetime | None = None
    log.info("scheduler up: dbt build every %s, daily jobs at %02d:00 UTC", every, daily_hour_utc)
    health.start(settings.database_url)
    while True:
        now = datetime.now(tz=UTC)
        try:
            # daily jobs: at daily_hour_utc, and once at startup, so a brand-new server loads
            # LTD's schedule immediately instead of waiting for 3 am
            if last_daily is None or (
                now.hour == daily_hour_utc and last_daily.date() != now.date()
            ):
                last_daily = now
                run_daily(settings)
            if last_build is None or now - last_build >= every:
                last_build = now
                built = run_dbt_build(settings)
                run_source_freshness(settings)
                if built and (
                    last_pages is None
                    or now - last_pages >= timedelta(hours=static_site.REBUILD_HOURS)
                ):
                    last_pages = now
                    try:
                        static_site.build(settings.database_url)
                    except Exception as exc:
                        log.exception("writing the plain report pages failed: %r", exc)
                try:
                    retention.run(settings)
                except Exception as exc:
                    log.exception("removing old detail failed: %r", exc)
        except Exception as exc:
            # the cause on this line: the dump lists the lines with ERROR, not what follows them
            log.exception("scheduled job failed: %r", exc)
        time.sleep(30)
