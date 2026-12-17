"""`make status` and the deploy watcher: what they say in each state of the pipeline."""

from __future__ import annotations

import re
import threading
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import psycopg
import pytest

from eugene_bus_reliability import scheduler, status
from eugene_bus_reliability.config import Settings

NOW = datetime(2026, 12, 16, 19, 2, tzinfo=UTC)  # 11:02 AM in Eugene


def test_hourly_models_are_the_ones_dbt_builds_hourly():
    models = Path(__file__).resolve().parents[1] / "dbt" / "models"
    hourly = sorted(p.stem for p in models.rglob("*.sql") if "**hourly_config()" in p.read_text())
    assert hourly == status.HOURLY_MODELS


def _state(**over) -> dict:
    base = {
        "now": NOW,
        "has_log": True,
        "positions_at": NOW - timedelta(seconds=20),
        "long": [],
        "last": (NOW - timedelta(minutes=14), NOW - timedelta(minutes=9), 0, "inv-1"),
        "failed_steps": [],
        "running": None,
        "cut_off": None,
        "times": [
            (True, False, 48, 5.4, 7.1),
            (True, True, 48, 8.3, 12.0),
            (False, False, 330, 5.2, 7.8),
        ],
        "steps": [(False, "fct_stop_events", 43.0, 9.8), (False, "new_model", 2.0, None)],
    }
    return {**base, **over}


def _line(text: str, label: str) -> str:
    return next(ln for ln in text.splitlines() if ln.startswith(label))


def test_a_healthy_pipeline_reads_on_schedule_with_nothing_running_or_stuck():
    text = status.render(_state())
    assert "WHERE THINGS STAND (11:02 AM)" in text
    assert _line(text, "UPDATES:") == (
        "UPDATES:      ON SCHEDULE. Last one finished 10:53 AM (9 min ago), 0 errors."
    )
    assert "no update is running; the next one starts by itself" in _line(text, "RIGHT NOW:")
    assert _line(text, "STUCK WORK:").startswith("STUCK WORK:   none")
    assert "ordinary 5.4, 7.1, 48;  with hourly tables 8.3, 12.0, 48" in text
    assert re.search(r"^fct_stop_events\s+43\.0\s+9\.8$", text, re.M)
    assert re.search(r"^new_model\s+2\.0\s+-$", text, re.M)


def test_a_running_update_names_its_step_and_flags_one_far_beyond_its_usual_time():
    running = {
        "started_at": NOW - timedelta(minutes=95),
        "full": False,
        "steps": [{"node": "fct_stop_events", "seconds": 5400.0, "usual": 10.0}],
    }
    line = _line(status.render(_state(running=running)), "RIGHT NOW:")
    assert "an update is running: started 9:27 AM, 95 min so far" in line
    assert "fct_stop_events (5400 s so far, usually 10 s)  <-- FAR BEYOND ITS USUAL TIME" in line
    ok = [{"node": "mart_lateness", "seconds": 300.0, "usual": 9.0}]  # an hourly recompute
    assert "FAR BEYOND" not in status.describe_steps(ok)
    assert status.describe_steps([]) == "between steps"


def test_a_full_rebuild_is_called_one():
    running = {"started_at": NOW - timedelta(minutes=50), "full": True, "steps": []}
    assert "A FULL REBUILD of every day is running" in status.render(_state(running=running))


def test_no_update_for_too_long_reads_late_unless_one_is_running():
    stale = (NOW - timedelta(minutes=140), NOW - timedelta(minutes=135), 0, "inv-1")
    assert "LATE. The last one finished 8:47 AM (2 h ago) and none is running" in status.render(
        _state(last=stale)
    )
    running = {"started_at": NOW - timedelta(minutes=120), "full": False, "steps": []}
    assert "LATE" not in status.render(_state(last=stale, running=running))


def test_errors_a_cut_off_update_and_stuck_queries_are_each_named():
    failed = (NOW - timedelta(minutes=14), NOW - timedelta(minutes=9), 2, "inv-1")
    text = status.render(_state(last=failed, failed_steps=["fct_stop_events", "mart_lateness"]))
    assert "THE LAST ONE HAD 2 ERROR(S) (failing: fct_stop_events, mart_lateness)" in text
    text = status.render(_state(cut_off=(NOW - timedelta(minutes=200),)))
    assert "The one that started 7:42 AM never finished" in text
    text = status.render(_state(long=[("07:32:18", "active", "IO", "create table x")]))
    assert "STUCK WORK:   YES: 1 database queries have been running over 20 minutes" in text
    assert "07:32:18 | active | IO | create table x" in text


def test_a_new_database_says_so():
    text = status.render({"now": NOW, "has_log": False, "positions_at": None, "long": []})
    assert "none has finished yet" in text and "BUS DATA:     none collected yet." in text


# ---- against a real database -------------------------------------------------------------

ANALYTICS = """
    create schema if not exists analytics;
    create table if not exists analytics.build_log (started_at timestamptz, finished_at timestamptz,
        invocation_id text, n_errors integer, n_warnings integer, db_bytes bigint, full_refresh boolean);
    create table if not exists analytics.build_step_log (invocation_id text, logged_at timestamptz default now(),
        node text, kind text, seconds float8, status text);
    create table if not exists analytics.build_failure (failed_at timestamptz, full_refresh boolean,
        version text, message text);
    truncate analytics.build_log, analytics.build_step_log, analytics.build_failure;
"""


@pytest.fixture
def pipeline_db(database_url):
    with psycopg.connect(database_url) as conn:
        conn.execute(ANALYTICS)
    yield Settings(
        database_url=database_url,
        gtfs_static_url="unused",
        trip_updates_url="https://x/tu",
        vehicle_positions_url="https://x/vp",
        alerts_url="https://x/al",
        poll_interval_seconds=0,
        raw_archive_dir=Path("."),
    )
    with psycopg.connect(database_url) as conn:
        conn.execute(
            "truncate analytics.build_log, analytics.build_step_log, analytics.build_failure"
        )


def _build(conn, inv, started_min_ago, minutes, errors=0, full=False, steps=()):
    """A build that started `started_min_ago` minutes ago; minutes=None leaves it unfinished."""
    conn.execute(
        """insert into analytics.build_log (started_at, finished_at, invocation_id, n_errors, full_refresh)
           values (now() - make_interval(mins => %s),
                   now() - make_interval(mins => %s) + make_interval(secs => %s), %s, %s, %s)""",
        (
            started_min_ago,
            started_min_ago,
            None if minutes is None else minutes * 60,
            inv,
            None if minutes is None else errors,
            full,
        ),
    )
    for node, seconds, state in steps:
        conn.execute(
            """insert into analytics.build_step_log (invocation_id, logged_at, node, kind, seconds, status)
               values (%s, now() - make_interval(mins => %s), %s, 'model', %s, %s)""",
            (inv, started_min_ago, node, seconds, state),
        )


@pytest.mark.integration
def test_status_reads_update_times_and_steps_from_the_build_logs(pipeline_db):
    with psycopg.connect(pipeline_db.database_url) as conn:
        _build(conn, "old-a", 3000, 5.0, steps=[("fct_stop_events", 10.0, "success")])
        _build(conn, "old-b", 2900, 8.0, steps=[("mart_lateness", 200.0, "success")])
        _build(conn, "full", 2000, 30.0, full=True, steps=[("fct_stop_events", 900.0, "success")])
        _build(conn, "new-a", 40, 7.0, steps=[("fct_stop_events", 43.0, "success")])
        _build(conn, "new-b", 20, 6.0, steps=[("fct_stop_events", 41.0, "success")])
    text = status.report(pipeline_db)
    assert "ON SCHEDULE. Last one finished" in text and ", 0 errors." in text
    assert "no update is running" in text
    # the full rebuild is in neither group; the hourly update is apart from the ordinary ones
    assert re.search(r"last 24 hours:\s+ordinary 6\.5, 7\.0, 2$", text, re.M)
    assert re.search(
        r"7 days before:\s+ordinary 5\.0, 5\.0, 1;  with hourly tables 8\.0, 8\.0, 1$", text, re.M
    )
    assert re.search(r"^fct_stop_events\s+42\.0\s+10\.0$", text, re.M)


@pytest.mark.integration
def test_an_unfinished_row_alone_is_not_a_running_update(pipeline_db):
    """An update that was cut off leaves its row unfinished; dbt must also be connected."""
    with psycopg.connect(pipeline_db.database_url) as conn:
        _build(conn, "ok", 60, 6.0)
        _build(conn, "cut", 30, None)
        assert status.running_update(conn) is None
    text = status.report(pipeline_db)
    assert "never finished (it was cut off or crashed)" in text
    with (
        psycopg.connect(pipeline_db.database_url, application_name="dbt") as dbt,
        psycopg.connect(pipeline_db.database_url) as conn,
    ):
        dbt.execute("select 1")
        running = status.running_update(conn)
        assert running is not None and running["full"] is False and running["steps"] == []


@pytest.mark.integration
def test_the_deploy_watcher_ends_with_ready_failed_or_no_update(
    pipeline_db, capsys, monkeypatch, tmp_path
):
    # the watcher fingerprints the dbt project, which lives at /app/dbt only inside the containers
    (tmp_path / "dbt_project.yml").write_text("name: x\n")
    monkeypatch.setattr(scheduler, "DBT_DIR", tmp_path)
    monkeypatch.setattr(scheduler.time, "sleep", lambda s: None)
    since = datetime.now(tz=UTC) - timedelta(minutes=10)
    with psycopg.connect(pipeline_db.database_url) as conn:
        _build(conn, "before-restart", 30, 6.0, errors=3)  # an older update's errors don't count
    assert scheduler.wait_ready(pipeline_db, timeout_minutes=0, since=since) == 1
    assert "NO UPDATE HAS STARTED after 0 minutes of watching" in capsys.readouterr().out

    with psycopg.connect(pipeline_db.database_url) as conn:
        _build(conn, "first", 8, 6.2)
    assert scheduler.wait_ready(pipeline_db, since=since) == 0
    out = capsys.readouterr().out
    assert "watching the first update since the scheduler started at" in out
    assert re.search(r"READY: that update finished at .* \(6\.2 min, 0 errors\)", out)

    with psycopg.connect(pipeline_db.database_url) as conn:
        conn.execute("truncate analytics.build_log")
        _build(conn, "first", 8, 6.0, errors=2)
    assert scheduler.wait_ready(pipeline_db, since=since) == 1
    assert "with 2 error(s)" in capsys.readouterr().out


@pytest.mark.integration
def test_an_hourly_steps_usual_time_is_that_of_the_runs_that_recomputed_it(pipeline_db):
    """mart_lateness skips three runs in four in 10 s and recomputes in minutes. Shown against
    the skips, a normal recompute read as "568 s so far, usually 10 s"."""
    comment = (
        '/* {"app": "dbt", "node_id": "model.eugene_bus_reliability.%s"} */ select pg_sleep(3)'
    )
    with psycopg.connect(pipeline_db.database_url) as conn:
        for i, (lateness, stop_events) in enumerate(
            [(10, 40), (9, 44), (11, 46), (540, 45), (580, 47)]
        ):
            _build(
                conn,
                f"b{i}",
                600 - i * 15,
                6.0,
                steps=[
                    ("mart_lateness", lateness, "success"),
                    ("fct_stop_events", stop_events, "success"),
                ],
            )
        _build(conn, "now", 1, None)

    def run(node):
        with psycopg.connect(
            pipeline_db.database_url, application_name="dbt", autocommit=True
        ) as dbt:
            dbt.execute(comment % node)

    threads = [
        threading.Thread(target=run, args=(n,)) for n in ("mart_lateness", "fct_stop_events")
    ]
    for t in threads:
        t.start()
    time.sleep(1)
    with psycopg.connect(pipeline_db.database_url) as conn:
        usual = {s["node"]: s["usual"] for s in status.steps_in_progress(conn)}
    for t in threads:
        t.join()
    assert usual == {"mart_lateness": 560.0, "fct_stop_events": 45.0}
