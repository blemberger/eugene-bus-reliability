"""Where things stand, on one screen: `make status` (laptop) / `make server-status` (server).

Answers, from the database alone, the questions a person has when something seems off: did the
last update work, is one running now and which step is it on, is anything stuck, is the bus
data still arriving, and are updates taking longer than they used to. The deploy watcher
(scheduler.wait_ready) uses the same helpers for its progress lines.

An "update" is one scheduled `dbt build` (every 15 minutes). The models in HOURLY_MODELS
recompute at most once an hour (dbt/macros/hourly.sql), so updates that include one take longer;
their times are reported apart from the ordinary ones.
"""

from __future__ import annotations

from datetime import UTC, datetime
from zoneinfo import ZoneInfo

import psycopg

from eugene_bus_reliability import retention
from eugene_bus_reliability.config import Settings

LOCAL_TZ = ZoneInfo("America/Los_Angeles")

# the models built with hourly_config() (tests/test_status.py checks this list against dbt/models)
HOURLY_MODELS = [
    "mart_calibration",
    "mart_lateness",
    "mart_prediction_error_ranges",
    "mart_stop_route_hourly",
]

# An update counts as "with hourly tables" by these: the ones that take minutes. The fourth was
# rebuilt at every update until December 2026 and would put all the updates before then in
# that group.
HEAVY_HOURLY = [m for m in HOURLY_MODELS if m != "mart_stop_route_hourly"]

# recounted once a day (dbt/macros/monthly.sql), minutes each; skipped in a second otherwise
DAILY_MODELS = ["mart_countdown_monthly", "mart_prediction_error_monthly"]

LONG_QUERY_MINUTES = 20  # an update's longest step takes a few minutes
LATE_MINUTES = 40  # updates start every 15 minutes and take 5 to 15

# every finished update of the last 8 days that was not a full rebuild, marked recent (the last
# 24 hours) or not, and hourly (it recomputed an hourly model) or not
_UPDATES = """
    with h as (
        select invocation_id, sum(seconds) as hourly_seconds
        from analytics.build_step_log
        where node = any(%(hourly)s) and logged_at > now() - interval '9 days'
        group by 1
    )
    select b.invocation_id,
           extract(epoch from b.finished_at - b.started_at) / 60.0 as minutes,
           b.started_at > now() - interval '24 hours' as recent,
           coalesce(h.hourly_seconds, 0) > 60 as hourly
    from analytics.build_log b
    left join h using (invocation_id)
    where b.finished_at is not null and not coalesce(b.full_refresh, false)
      and b.started_at > now() - interval '8 days'
"""


def clock(ts: datetime) -> str:
    """9:05 AM, Eugene time."""
    return ts.astimezone(LOCAL_TZ).strftime("%-I:%M %p")


def _has(conn: psycopg.Connection, table: str) -> bool:
    return conn.execute("select to_regclass(%s) is not null", (table,)).fetchone()[0]


def steps_in_progress(conn: psycopg.Connection) -> list[dict]:
    """The dbt steps running right now: name, seconds so far, and the step's usual seconds:
    the median of its runs in the last 3 days (None for a step with no history). An hourly
    model skips three runs in four in about 10 s, so its usual time is that of the runs that
    recomputed it (over half a minute)."""
    rows = conn.execute(
        """
        with running as (
            select split_part(split_part(split_part(query, '"node_id": "', 2), '"', 1), '.', 3) as node,
                   extract(epoch from now() - query_start) as seconds
            from pg_stat_activity
            where state = 'active' and backend_type = 'client backend'
              and query like '/* {"app": "dbt"%%' and pid <> pg_backend_pid()
        )
        select r.node, max(r.seconds),
               (select percentile_cont(0.5) within group (order by s.seconds)
                from analytics.build_step_log s
                join analytics.build_log b using (invocation_id)
                where s.node = r.node and s.logged_at > now() - interval '3 days'
                  and not coalesce(b.full_refresh, false)
                  and (s.seconds > 30 or not s.node = any(%(hourly)s)))
        from running r where r.node <> '' group by r.node order by 2 desc
        """,
        {"hourly": HOURLY_MODELS + DAILY_MODELS},
    ).fetchall()
    return [{"node": n, "seconds": float(s), "usual": u} for n, s, u in rows]


def describe_steps(steps: list[dict]) -> str:
    """'fct_stop_events (40 s so far, usually 10 s)', flagged when far beyond its usual time."""
    if not steps:
        return "between steps"
    parts = []
    for s in steps:
        usual = f", usually {s['usual']:.0f} s" if s["usual"] is not None else ""
        far = s["seconds"] > max(600.0, 10 * (s["usual"] or 0))
        flag = "  <-- FAR BEYOND ITS USUAL TIME" if far else ""
        parts.append(f"{s['node']} ({s['seconds']:.0f} s so far{usual}){flag}")
    return ", ".join(parts)


def running_update(conn: psycopg.Connection) -> dict | None:
    """The update dbt is running right now, or None. An unfinished row in build_log is not
    enough (an update that was cut off leaves one behind), so dbt must also be connected."""
    row = conn.execute(
        """select started_at, coalesce(full_refresh, false) from analytics.build_log
           where finished_at is null order by started_at desc limit 1"""
    ).fetchone()
    connected = conn.execute(
        "select count(*) from pg_stat_activity where application_name = 'dbt' and pid <> pg_backend_pid()"
    ).fetchone()[0]
    if not row or not connected:
        return None
    newer = conn.execute(
        "select 1 from analytics.build_log where started_at > %s limit 1", (row[0],)
    ).fetchone()
    if newer:
        return None
    return {"started_at": row[0], "full": row[1], "steps": steps_in_progress(conn)}


def long_queries(conn: psycopg.Connection) -> list[tuple[str, str, str, str]]:
    return conn.execute(
        """select (now() - query_start)::interval(0)::text, state, coalesce(wait_event_type, 'cpu'),
                  left(regexp_replace(query, '\\s+', ' ', 'g'), 160)
           from pg_stat_activity
           where state <> 'idle' and pid <> pg_backend_pid()
             and backend_type in ('client backend', 'parallel worker')
             and now() - query_start > make_interval(mins => %s)
           order by query_start""",
        (LONG_QUERY_MINUTES,),
    ).fetchall()


def usual_minutes(conn: psycopg.Connection) -> tuple[float, float] | None:
    """How long an update usually takes: the 10th and 90th percentile, in minutes, of the last
    3 days' updates (full rebuilds left out). None when there is no history."""
    row = conn.execute(
        """select percentile_cont(0.1) within group (order by m), percentile_cont(0.9) within group (order by m)
           from (select extract(epoch from finished_at - started_at) / 60.0 as m
                 from analytics.build_log
                 where finished_at is not null and not coalesce(full_refresh, false)
                   and started_at > now() - interval '3 days') x"""
    ).fetchone()
    return (float(row[0]), float(row[1])) if row and row[0] is not None else None


def gather(conn: psycopg.Connection) -> dict:
    """Everything render() needs, read in one go."""
    d: dict = {"now": datetime.now(tz=UTC), "has_log": _has(conn, "analytics.build_log")}
    d["positions_at"] = conn.execute(
        "select max(fetched_at) from rt.fetch where feed = 'vehicle_positions'"
    ).fetchone()[0]
    d["long"] = long_queries(conn)
    if not d["has_log"]:
        return d
    d["last"] = conn.execute(
        """select started_at, finished_at, coalesce(n_errors, 0), invocation_id from analytics.build_log
           where finished_at is not null order by finished_at desc limit 1"""
    ).fetchone()
    d["failed_steps"] = []
    if d["last"] and d["last"][2]:
        d["failed_steps"] = [
            r[0]
            for r in conn.execute(
                """select node from analytics.build_step_log
                   where invocation_id = %s and status in ('error', 'fail', 'runtime error') order by 1""",
                (d["last"][3],),
            )
        ]
    d["running"] = running_update(conn)
    d["cut_off"] = conn.execute(
        """select started_at from analytics.build_log
           where finished_at is null and started_at > coalesce((select max(started_at) from analytics.build_log
                                                                where finished_at is not null), '-infinity')
           order by started_at desc limit 1"""
    ).fetchone()
    params = {"hourly": HEAVY_HOURLY + DAILY_MODELS}
    d["times"] = conn.execute(
        f"""select recent, hourly, count(*), percentile_cont(0.5) within group (order by minutes), max(minutes)
            from ({_UPDATES}) u group by 1, 2""",
        params,
    ).fetchall()
    d["steps"] = conn.execute(
        f"""with s as (
                select u.hourly, u.recent, s.node,
                       percentile_cont(0.5) within group (order by s.seconds) as typical
                from analytics.build_step_log s join ({_UPDATES}) u using (invocation_id)
                group by 1, 2, 3
            )
            select a.hourly, a.node, a.typical, o.typical
            from s a left join s o on o.node = a.node and o.hourly = a.hourly and not o.recent
            where a.recent order by a.hourly, a.typical desc""",
        params,
    ).fetchall()
    d["detail"] = old_detail(conn)
    return d


def old_detail(conn: psycopg.Connection) -> dict | None:
    """Where the removal of old detail stands (retention.py); None before its first round."""
    if not _has(conn, "analytics.retention_log"):
        return None
    today = conn.execute(f"select {retention.SERVICE_TODAY}").fetchone()[0]
    return {
        "waiting": retention.waiting(conn, today),
        "removed_24h": conn.execute(
            "select count(*) from analytics.retention_log where done_at > now() - interval '24 hours'"
        ).fetchone()[0],
        "disagree": conn.execute(
            """select table_name, to_char(month, 'FMMonth YYYY'), n_detail, n_kept
               from analytics.retention_month where n_detail <> n_kept order by 1, month"""
        ).fetchall(),
        "rewritten": conn.execute(
            """select count(*), coalesce(sum(bytes_before - bytes_after), 0)
               from analytics.retention_compact where finished_at is not null"""
        ).fetchone(),
        "to_rewrite": conn.execute(
            """select count(distinct l.table_name) from analytics.retention_log l
               where not exists (select 1 from analytics.retention_compact c
                                 where c.table_name = l.table_name and c.finished_at is not null)"""
        ).fetchone()[0],
    }


def describe_detail(x: dict) -> str:
    keep = f"at least the latest {retention.KEEP_DAYS} days are kept in full"
    if x["disagree"]:
        t, month, n_detail, n_kept = x["disagree"][0]
        return (
            f"NOT REMOVING from {t}: its monthly counts for {month} hold {n_kept:,} and the "
            f"detail {n_detail:,}. Nothing is lost; paste this output to Claude."
        )
    days = sum(x["waiting"].values())
    if days:
        text = (
            f"{keep}; {days} older table-days still to remove, a minute's worth after each "
            f"update ({x['removed_24h']} removed in the last 24 hours)."
        )
    else:
        text = f"{keep}; nothing older is left to remove."
    n, freed = x["rewritten"]
    if x["to_rewrite"] and not days:
        text += f" Disk space of {x['to_rewrite']} tables comes back between 1 and 4 am."
    elif n and not x["to_rewrite"]:
        text += f" {freed / 1024**3:.1f} GB went back to the disk."
    return text


def _ago(now: datetime, ts: datetime) -> str:
    mins = round((now - ts).total_seconds() / 60)
    return f"{mins} min ago" if mins < 120 else f"{mins / 60:.0f} h ago"


def render(d: dict) -> str:
    """The report, from what gather() read. Pure text formatting."""
    now = d["now"]
    out = [f"================ EUGENE BUS WATCH: WHERE THINGS STAND ({clock(now)}) ================"]
    running = d.get("running")
    last = d.get("last")
    if not d["has_log"] or (not last and not running):
        out.append(
            "UPDATES:      none has finished yet (a new database: the first one computes every day)."
        )
    elif not last:
        out.append("UPDATES:      the first one is running.")
    else:
        mins = (now - last[1]).total_seconds() / 60
        finished = f"finished {clock(last[1])} ({_ago(now, last[1])})"
        if last[2]:
            steps = f" (failing: {', '.join(d['failed_steps'])})" if d["failed_steps"] else ""
            out.append(
                f"UPDATES:      THE LAST ONE HAD {last[2]} ERROR(S){steps}. It {finished}. "
                "Paste this output to Claude."
            )
        elif mins > LATE_MINUTES and not running:
            out.append(
                f"UPDATES:      LATE. The last one {finished} and none is running; they should "
                "start every 15 minutes. Paste this output to Claude."
            )
        else:
            out.append(f"UPDATES:      ON SCHEDULE. Last one {finished}, 0 errors.")
    if running:
        mins = round((now - running["started_at"]).total_seconds() / 60)
        what = "A FULL REBUILD of every day" if running["full"] else "an update"
        out.append(
            f"RIGHT NOW:    {what} is running: started {clock(running['started_at'])}, {mins} min so far. "
            f"Step in progress: {describe_steps(running['steps'])}"
        )
    elif d.get("cut_off"):
        out.append(
            f"RIGHT NOW:    no update is running. The one that started {clock(d['cut_off'][0])} never "
            "finished (it was cut off or crashed); the next one starts by itself."
        )
    else:
        out.append("RIGHT NOW:    no update is running; the next one starts by itself.")
    if d["long"]:
        out.append(
            f"STUCK WORK:   YES: {len(d['long'])} database queries have been running over "
            f"{LONG_QUERY_MINUTES} minutes (listed below). Paste this output to Claude."
        )
    else:
        out.append(
            f"STUCK WORK:   none (no database query has been running over {LONG_QUERY_MINUTES} minutes)."
        )
    if d["positions_at"]:
        out.append(
            f"BUS DATA:     latest positions downloaded {clock(d['positions_at'])} ({_ago(now, d['positions_at'])})."
        )
    else:
        out.append("BUS DATA:     none collected yet.")
    if d.get("detail"):
        out.append(f"OLD DETAIL:   {describe_detail(d['detail'])}")

    times = {
        (recent, hourly): (n, typical, longest)
        for recent, hourly, n, typical, longest in d.get("times", [])
    }
    if times:
        out.append("UPDATE TIMES, in minutes (typical, longest, how many):")
        for recent, label in ((True, "last 24 hours"), (False, "7 days before")):
            cells = []
            for hourly, kind in ((False, "ordinary"), (True, "with hourly tables")):
                if (recent, hourly) in times:
                    n, typical, longest = times[(recent, hourly)]
                    cells.append(f"{kind} {typical:.1f}, {longest:.1f}, {n}")
            if cells:
                out.append(f"              {label + ':':<15} {';  '.join(cells)}")

    out += ["", "---------------- details ----------------"]
    for hourly, title in ((False, "ordinary updates"), (True, "updates with hourly tables")):
        rows = [r for r in d.get("steps", []) if r[0] == hourly][:12]
        if rows:
            out.append(
                f"-- {title}, slowest steps: typical seconds in the last 24 hours, in the 7 days before"
            )
            for _, node, recent_s, before_s in rows:
                before = f"{before_s:8.1f}" if before_s is not None else f"{'-':>8}"
                out.append(f"{node[:46]:<46}{recent_s:8.1f}{before}")
    out.append(f"-- database queries running over {LONG_QUERY_MINUTES} minutes")
    out += [" | ".join(r) for r in d["long"]] or ["(none)"]
    return "\n".join(out)


def report(settings: Settings) -> str:
    with psycopg.connect(settings.database_url) as conn:
        return render(gather(conn))
