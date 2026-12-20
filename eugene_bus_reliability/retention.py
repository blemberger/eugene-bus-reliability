"""Old detail is removed from the database once nothing needs it there.

Six tables hold one row per prediction, position or message, and were most of the database
and all of its growth. They are kept in full for the latest KEEP_DAYS days:

  marts.fct_prediction_errors   its months stay as counts in marts.mart_prediction_error_monthly
  marts.fct_countdown_samples   its months stay as counts in marts.mart_countdown_monthly
  rt.prediction_history, rt.vehicle_position, rt.trip_update: copies of messages that the raw
      archive keeps for good (`make replay` loads them again)
  intermediate.int_positions_along_shape: computed from the positions

Nothing on the site reads older rows of these (the pages' all-data figures come from the daily
and monthly tables and from fct_stop_events, which keep every day).

A day of one of the first two is removed only when its month is closed (the monthly models
recount this month and last from the detail: dbt/macros/monthly.sql) and the month's counts
have been checked against the detail, once, before the first of its days goes. If they differ
nothing of that table is removed and `make status` says so.

The scheduler calls run() after every update. It removes the oldest days first, one day of one
table per transaction, for at most BUDGET_S seconds, so catching up on a long history is spread
over a day or two of updates and no single step is long. Deleting rows doesn't shrink a table's
file; once a table has caught up for the first time it is rewritten without the gaps (VACUUM
FULL), once, between 1 and 4 am, when no buses run and the poller has nothing to store.
"""

from __future__ import annotations

import logging
import shutil
import time
from dataclasses import dataclass
from datetime import date, timedelta

import psycopg

from eugene_bus_reliability.config import Settings

log = logging.getLogger(__name__)

KEEP_DAYS = 45
BUDGET_S = 60
TZ = "America/Los_Angeles"
# today's service date in Eugene (the day rolls over at 3 am), as dbt/macros/monthly.sql has it
SERVICE_TODAY = f"((now() at time zone '{TZ}') - interval '3 hours')::date"
QUIET_HOURS = range(1, 4)  # Eugene time: no buses, so a table can be locked for some minutes
SPARE_BYTES = 2 * 1024**3  # free disk to keep while a table is rewritten
RECHECK_HOURS = 6  # a month whose counts disagreed is counted again after this long


@dataclass(frozen=True)
class Detail:
    table: str
    oldest: str  # SQL: the earliest day the table holds
    delete: str  # SQL: remove one day, %(day)s
    monthly: str | None = None  # the table that keeps its months
    counted: str | None = None  # the rows of it the monthly table counts
    day: str | None = None  # its service-date column


def _by_day(table: str, column: str, monthly: str | None = None, counted: str | None = None):
    return Detail(
        table,
        f"select min({column}) from {table}",
        f"delete from {table} where {column} = %(day)s",
        monthly,
        counted,
        column,
    )


_LOCAL_DAY = f"(%(day)s::date)::timestamp at time zone '{TZ}'"
_NEXT_DAY = f"(%(day)s::date + 1)::timestamp at time zone '{TZ}'"

TABLES = [
    _by_day(
        "marts.fct_prediction_errors",
        "service_date",
        "marts.mart_prediction_error_monthly",
        "horizon_min between 0 and 30",
    ),
    _by_day(
        "marts.fct_countdown_samples",
        "service_date",
        "marts.mart_countdown_monthly",
        "in_comparison and ahead_min in (2, 5, 10, 15)",
    ),
    _by_day("rt.prediction_history", "start_date"),
    _by_day("intermediate.int_positions_along_shape", "service_date"),
    # positions of buses on no trip have no service date: by the day of the report
    Detail(
        "rt.vehicle_position",
        f"select (min(position_timestamp) at time zone '{TZ}')::date from rt.vehicle_position",
        "delete from rt.vehicle_position "
        f"where position_timestamp >= {_LOCAL_DAY} and position_timestamp < {_NEXT_DAY}",
    ),
    # one row per trip in each message: by the day the message was fetched
    Detail(
        "rt.trip_update",
        f"select (f.fetched_at at time zone '{TZ}')::date from rt.fetch f "
        "where f.fetch_id = (select min(fetch_id) from rt.trip_update)",
        "delete from rt.trip_update where fetch_id in ("
        "  select fetch_id from rt.fetch where feed = 'trip_updates'"
        f"    and fetched_at >= {_LOCAL_DAY} and fetched_at < {_NEXT_DAY})",
    ),
]

SETUP = """
create schema if not exists analytics;
create table if not exists analytics.retention_log (
    table_name text not null, day date not null, n_rows bigint not null, seconds real not null,
    done_at timestamptz not null default now());
create index if not exists retention_log_done_at_idx on analytics.retention_log (done_at);
create table if not exists analytics.retention_month (
    table_name text not null, month date not null, n_detail bigint not null,
    n_kept bigint not null, checked_at timestamptz not null default now(),
    primary key (table_name, month));
create table if not exists analytics.retention_compact (
    table_name text primary key, bytes_before bigint not null, bytes_after bigint,
    started_at timestamptz not null default now(), finished_at timestamptz);
"""


def _exists(conn, table: str) -> bool:
    return conn.execute("select to_regclass(%s) is not null", (table,)).fetchone()[0]


def first_removable(d: Detail, today: date) -> date:
    """Days before this one may be removed from d: older than KEEP_DAYS and, for a table whose
    months are kept as counts, in a closed month (before the first of last month)."""
    keep_from = today - timedelta(days=KEEP_DAYS)
    if not d.monthly:
        return keep_from
    last_month = (today.replace(day=1) - timedelta(days=1)).replace(day=1)
    return min(keep_from, last_month)


def month_checked(conn, d: Detail, month: date) -> bool:
    """True once the monthly table's counts for `month` equal the detail's. Checked while the
    month's detail is whole, before its first day is removed, and recorded; a month that
    doesn't agree is recorded too (n_kept <> n_detail) and counted again after RECHECK_HOURS
    (counting a month of detail takes a while)."""
    row = conn.execute(
        "select n_detail = n_kept, checked_at > now() - %s * interval '1 hour' "
        "from analytics.retention_month where table_name = %s and month = %s",
        (RECHECK_HOURS, d.table, month),
    ).fetchone()
    if row and (row[0] or row[1]):
        return bool(row[0])
    if not _exists(conn, d.monthly):
        return False
    n_detail, n_kept = conn.execute(
        f"select (select count(*) from {d.table} "
        f"         where {d.day} >= %(m)s and {d.day} < (%(m)s::date + interval '1 month') "
        f"           and {d.counted}), "
        f"       (select coalesce(sum(n), 0) from {d.monthly} where month = %(m)s)",
        {"m": month},
    ).fetchone()
    conn.execute(
        "insert into analytics.retention_month (table_name, month, n_detail, n_kept) "
        "values (%s, %s, %s, %s) on conflict (table_name, month) do update "
        "set n_detail = excluded.n_detail, n_kept = excluded.n_kept, checked_at = now()",
        (d.table, month, n_detail, n_kept),
    )
    if n_detail != n_kept:
        log.warning(
            "%s %s: the monthly counts hold %s, the detail %s; nothing of it is removed",
            d.table,
            month.strftime("%B %Y"),
            n_kept,
            n_detail,
        )
    return n_detail == n_kept


def next_day(conn, d: Detail, today: date) -> date | None:
    """The oldest day of d that may be removed now, if any."""
    row = conn.execute(d.oldest).fetchone()
    oldest = row[0] if row else None
    if oldest is None or oldest >= first_removable(d, today):
        return None
    if d.monthly and not month_checked(conn, d, oldest.replace(day=1)):
        return None
    return oldest


def remove_day(conn, d: Detail, day: date) -> int:
    started = time.monotonic()
    with conn.transaction():
        n = conn.execute(d.delete, {"day": day}).rowcount
        conn.execute(
            "insert into analytics.retention_log (table_name, day, n_rows, seconds) "
            "values (%s, %s, %s, %s)",
            (d.table, day, n, time.monotonic() - started),
        )
    return n


def step(conn, today: date, budget_s: float = BUDGET_S) -> int:
    """Remove old days, the oldest first across the tables, until budget_s has passed. Returns
    how many table-days went."""
    deadline = time.monotonic() + budget_s
    tables = [d for d in TABLES if _exists(conn, d.table)]
    done = 0
    while tables and time.monotonic() < deadline:
        due = [(day, d) for d in tables if (day := next_day(conn, d, today)) is not None]
        if not due:
            break
        day, d = min(due, key=lambda x: x[0])
        if remove_day(conn, d, day) == 0:
            # nothing matched: leave this table for now instead of asking again and again
            log.warning("%s: no rows found for %s; left for the next update", d.table, day)
            tables.remove(d)
        done += 1
    return done


def waiting(conn, today: date) -> dict[str, int]:
    """How many days of each table are still to be removed."""
    out = {}
    for d in TABLES:
        if not _exists(conn, d.table):
            continue
        row = conn.execute(d.oldest).fetchone()
        oldest, limit = (row[0] if row else None), first_removable(d, today)
        if oldest is not None and oldest < limit:
            out[d.table] = (limit - oldest).days
    return out


def compact_one(conn, today: date, free_bytes: int) -> str | None:
    """Rewrite one table that has caught up for the first time, to give its freed space back
    to the disk. Returns the table, or None when none is ready or there is no room."""
    behind = waiting(conn, today)
    for d in TABLES:
        if d.table in behind or not _exists(conn, d.table):
            continue
        removed = conn.execute(
            "select coalesce(sum(n_rows), 0) from analytics.retention_log where table_name = %s",
            (d.table,),
        ).fetchone()[0]
        already = conn.execute(
            "select finished_at is not null from analytics.retention_compact where table_name = %s",
            (d.table,),
        ).fetchone()
        if not removed or (already and already[0]):
            continue
        size = conn.execute("select pg_total_relation_size(%s::regclass)", (d.table,)).fetchone()[0]
        if free_bytes < size + SPARE_BYTES:  # the copy is smaller than the table; this is the bound
            log.warning("%s: not rewritten, %.1f GB free", d.table, free_bytes / 1024**3)
            continue
        conn.execute(
            "insert into analytics.retention_compact (table_name, bytes_before) values (%s, %s) "
            "on conflict (table_name) do update "
            "set bytes_before = excluded.bytes_before, started_at = now(), finished_at = null",
            (d.table, size),
        )
        log.info("rewriting %s without its removed rows (%.1f GB now)", d.table, size / 1024**3)
        conn.execute("set lock_timeout = '60s'")
        conn.execute("set statement_timeout = '45min'")
        conn.execute(f"vacuum (full, analyze) {d.table}")
        conn.execute(
            "update analytics.retention_compact set finished_at = now(), "
            "bytes_after = pg_total_relation_size(%s::regclass) where table_name = %s",
            (d.table, d.table),
        )
        return d.table
    return None


def run(settings: Settings, budget_s: float = BUDGET_S) -> None:
    """One round, after an update: remove old days for up to budget_s; in the quiet hours,
    rewrite one table that is ready for it."""
    with psycopg.connect(settings.database_url, autocommit=True) as conn:
        conn.execute(SETUP)
        conn.execute("set statement_timeout = '10min'")
        today, hour = conn.execute(
            f"select {SERVICE_TODAY}, extract(hour from now() at time zone '{TZ}')::int"
        ).fetchone()
        done = step(conn, today, budget_s)
        if done:
            left = sum(waiting(conn, today).values())
            log.info("old detail: %d table-days removed, %d to go", done, left)
        if hour in QUIET_HOURS:
            table = compact_one(conn, today, shutil.disk_usage("/").free)
            if table:
                log.info("%s rewritten", table)
