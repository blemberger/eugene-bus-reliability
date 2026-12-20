"""Old detail is removed only when nothing needs it: tests of retention.py on small tables."""

from datetime import date, timedelta

import psycopg
import pytest

from eugene_bus_reliability import retention, status

TODAY = date(2027, 2, 10)  # last month is January: December and earlier are closed months


@pytest.fixture
def detail_db(database_url):
    """The tables retention works on, as dbt and the poller would have left them: one row per
    day and kind from October 1, 2026 to TODAY, and monthly counts that agree with them."""
    with psycopg.connect(database_url, autocommit=True) as conn:
        conn.execute(
            """
            drop schema if exists marts cascade; drop schema if exists intermediate cascade;
            create schema marts; create schema intermediate; create schema if not exists analytics;
            drop table if exists analytics.retention_log, analytics.retention_month,
                                 analytics.retention_compact;
            create table marts.fct_prediction_errors (service_date date, horizon_min int, error_s int);
            create table marts.fct_countdown_samples (service_date date, in_comparison boolean, ahead_min int);
            create table intermediate.int_positions_along_shape (service_date date, trip_id text);
            create table marts.mart_prediction_error_monthly (month date, n bigint);
            create table marts.mart_countdown_monthly (month date, n bigint);
            insert into marts.fct_prediction_errors
                select d::date, h, 0 from generate_series(date '2026-10-01', date '{today}', '1 day') d,
                                           unnest(array[5, 20, 45]) h;
            insert into marts.fct_countdown_samples
                select d::date, c, a from generate_series(date '2026-10-01', date '{today}', '1 day') d,
                                          unnest(array[true, false]) c, unnest(array[1, 2, 5]) a;
            insert into intermediate.int_positions_along_shape
                select d::date, 't' from generate_series(date '2026-10-01', date '{today}', '1 day') d;
            insert into marts.mart_prediction_error_monthly
                select date_trunc('month', service_date)::date, count(*)
                from marts.fct_prediction_errors where horizon_min between 0 and 30 group by 1;
            insert into marts.mart_countdown_monthly
                select date_trunc('month', service_date)::date, count(*)
                from marts.fct_countdown_samples
                where in_comparison and ahead_min in (2, 5, 10, 15) group by 1;
            """.replace("{today}", TODAY.isoformat())
        )
        conn.execute(retention.SETUP)
        yield conn
        conn.execute(
            """drop schema marts cascade; drop schema intermediate cascade;
               drop table analytics.retention_log, analytics.retention_month,
                          analytics.retention_compact"""
        )


def _oldest(conn, table, column="service_date"):
    return conn.execute(f"select min({column}) from {table}").fetchone()[0]


def test_what_may_go_is_older_than_the_days_kept_and_for_counted_tables_in_a_closed_month():
    errors, raw = retention.TABLES[0], retention.TABLES[2]
    assert errors.monthly and not raw.monthly
    # February 10: 45 days back is December 27; last month began January 1
    assert retention.first_removable(raw, TODAY) == date(2026, 12, 27)
    assert retention.first_removable(errors, TODAY) == date(2026, 12, 27)
    # March 1: 45 days back is January 15, but January is not closed until April
    assert retention.first_removable(raw, date(2027, 3, 1)) == date(2027, 1, 15)
    assert retention.first_removable(errors, date(2027, 3, 1)) == date(2027, 1, 15)
    # January 31: last month began December 1, and 45 days back is December 17
    assert retention.first_removable(errors, date(2027, 1, 31)) == date(2026, 12, 1)
    assert retention.first_removable(raw, date(2027, 1, 31)) == date(2026, 12, 17)


def test_old_days_go_oldest_first_and_the_days_kept_stay(detail_db):
    conn = detail_db
    assert retention.waiting(conn, TODAY) == {
        "marts.fct_prediction_errors": 87,
        "marts.fct_countdown_samples": 87,
        "intermediate.int_positions_along_shape": 87,
    }
    assert retention.step(conn, TODAY, budget_s=0) == 0  # no time, nothing done
    done = retention.step(conn, TODAY, budget_s=30)
    assert done == 3 * 87
    assert retention.waiting(conn, TODAY) == {}
    for table in (
        "marts.fct_prediction_errors",
        "marts.fct_countdown_samples",
        "intermediate.int_positions_along_shape",
    ):
        assert _oldest(conn, table) == TODAY - timedelta(days=retention.KEEP_DAYS)
    assert retention.step(conn, TODAY, budget_s=30) == 0
    # one log line per table and day; each closed month checked once
    assert conn.execute("select count(*), sum(n_rows) from analytics.retention_log").fetchone() == (
        261,
        87 * (3 + 6 + 1),
    )
    assert conn.execute(
        "select count(*), bool_and(n_detail = n_kept) from analytics.retention_month"
    ).fetchone() == (6, True)
    # the monthly counts were not touched
    assert conn.execute("select sum(n) from marts.mart_prediction_error_monthly").fetchone()[0] == (
        2 * ((TODAY - date(2026, 10, 1)).days + 1)
    )


def test_a_month_whose_counts_disagree_keeps_its_detail(detail_db):
    conn = detail_db
    conn.execute(
        "update marts.mart_prediction_error_monthly set n = n - 1 where month = '2026-11-01'"
    )
    retention.step(conn, TODAY, budget_s=30)
    # October went; November and everything after it stays, for that table only
    assert _oldest(conn, "marts.fct_prediction_errors") == date(2026, 11, 1)
    assert _oldest(conn, "marts.fct_countdown_samples") == date(2026, 12, 27)
    report = status.describe_detail(status.old_detail(conn) | {"waiting": {"x": 1}})
    assert report.startswith("NOT REMOVING from marts.fct_prediction_errors")
    assert "November 2026" in report
    # put right (the next daily recount would), it carries on
    conn.execute(
        "update marts.mart_prediction_error_monthly set n = n + 1 where month = '2026-11-01'"
    )
    conn.execute("update analytics.retention_month set checked_at = now() - interval '7 hours'")
    retention.step(conn, TODAY, budget_s=30)
    assert _oldest(conn, "marts.fct_prediction_errors") == date(2026, 12, 27)


def test_without_its_monthly_table_a_counted_table_keeps_everything(detail_db):
    conn = detail_db
    conn.execute("drop table marts.mart_countdown_monthly")
    retention.step(conn, TODAY, budget_s=30)
    assert _oldest(conn, "marts.fct_countdown_samples") == date(2026, 10, 1)
    assert _oldest(conn, "marts.fct_prediction_errors") == date(2026, 12, 27)


def test_a_table_is_rewritten_once_when_it_has_caught_up_and_there_is_room(detail_db):
    conn = detail_db
    plenty = 100 * 1024**3
    assert retention.compact_one(conn, TODAY, plenty) is None  # nothing removed yet
    retention.step(conn, TODAY, budget_s=30)
    assert retention.compact_one(conn, TODAY, free_bytes=0) is None  # no room: left alone
    done = {retention.compact_one(conn, TODAY, plenty) for _ in range(3)}
    assert done == {
        "marts.fct_prediction_errors",
        "marts.fct_countdown_samples",
        "intermediate.int_positions_along_shape",
    }
    assert retention.compact_one(conn, TODAY, plenty) is None  # once each
    text = status.describe_detail(status.old_detail(conn))
    assert "nothing older is left to remove" in text and "went back to the disk" in text
