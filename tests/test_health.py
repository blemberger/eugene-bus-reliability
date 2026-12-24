"""The server's report on itself, which the hourly check on GitHub reads (health.py)."""

from __future__ import annotations

import inspect
import json

import psycopg
import pytest

from eugene_bus_reliability import health, scheduler, site_check


def test_the_file_is_replaced_whole(tmp_path):
    target = tmp_path / health.FILE
    health.write(target, {"a": 1})
    health.write(target, {"a": 2})
    assert json.loads(target.read_text()) == {"a": 2}
    assert [p.name for p in target.parent.iterdir()] == ["health.json"]  # no half-written file left


def test_a_database_that_cant_be_asked_is_written_down_too(tmp_path):
    # the check then tells "the database is away" from "the scheduler has stopped"
    d = health.gather("postgresql://nobody@127.0.0.1:1/none", tmp_path)
    assert d["database"].startswith("unreachable: ") and "written" in d
    assert 0 <= d["disk_used_pct"] <= 100 and d["disk_free_gb"] >= 0
    (found,) = site_check.judge_data(d, site_check.parse_time(d["written"]))
    assert found.key == "database"


def test_the_scheduler_writes_it_from_a_thread_of_its_own():
    # its main loop is busy for minutes while an update runs
    assert "health.start(settings.database_url)" in inspect.getsource(scheduler.main)


BUILD_LOG = """
    create schema if not exists analytics;
    create table if not exists analytics.build_log (started_at timestamptz, finished_at timestamptz,
        invocation_id text, n_errors integer, n_warnings integer, db_bytes bigint, full_refresh boolean);
    truncate analytics.build_log;
    truncate rt.fetch restart identity cascade;
"""


def _update(conn, started_min_ago: float, minutes: float | None, errors: int = 0, full=False):
    conn.execute(
        """insert into analytics.build_log (started_at, finished_at, n_errors, full_refresh)
           values (now() - make_interval(secs => %s),
                   now() - make_interval(secs => %s) + make_interval(secs => %s), %s, %s)""",
        (
            started_min_ago * 60,
            started_min_ago * 60,
            None if minutes is None else minutes * 60,
            None if minutes is None else errors,
            full,
        ),
    )


@pytest.mark.integration
def test_the_facts_are_read_from_the_database(database_url):
    with psycopg.connect(database_url, autocommit=True) as conn:
        conn.execute(BUILD_LOG)
        new = health.facts(conn)  # a new database: nothing to be late with
        assert new["positions_age_s"] is None and new["update_finished_age_s"] is None

        conn.execute(
            """insert into rt.fetch (feed, fetched_at, header_timestamp, entity_count, byte_size, sha256)
               values ('vehicle_positions', now() - interval '40 seconds', now(), 1, 1, '\\x00'),
                      ('alerts', now(), now(), 1, 1, '\\x00')"""
        )
        _update(conn, 60, 5)
        _update(conn, 45, 5, errors=2)
        _update(conn, 30, 5, errors=1)
        _update(conn, 10, None)  # running now... if dbt is connected
        d = health.facts(conn)
        assert 39 <= d["positions_age_s"] <= 45
        assert 24 * 60 <= d["update_finished_age_s"] <= 26 * 60
        assert d["update_errors_in_a_row"] == 2
        assert d["update_running_s"] is None  # an unfinished row alone is an update cut off
        assert d["db_gb"] >= 0
        with psycopg.connect(database_url, application_name="dbt"):
            d = health.facts(conn)
            assert 9 * 60 <= d["update_running_s"] <= 11 * 60 and d["update_full"] is False
        conn.execute("truncate analytics.build_log; truncate rt.fetch restart identity cascade")
