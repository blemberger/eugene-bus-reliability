"""Shared helpers for the dashboard: database access, formatting, filters."""

from __future__ import annotations

import contextlib
import contextvars
import functools
import math
import os
import pickle
import queue
import re
import sys
import threading
import time
import traceback
import uuid
from datetime import date, datetime, timedelta
from datetime import time as dtime
from html import escape as html_escape
from pathlib import Path
from urllib.parse import quote

import pandas as pd
import plotly.graph_objects as go
import psycopg
import streamlit as st


def _database_url() -> str:
    return os.environ.get("DATABASE_URL", "")


DATABASE_URL = _database_url()
LOCAL_TZ = "America/Los_Angeles"

STATUS_COLOR = {
    "early": "#e6a100",
    "on_time": "#2e8b57",
    "late": "#d9534f",
    "very_late": "#8b0000",
    "unknown": "#9e9e9e",
}
# The site's colours, by the job each does:
# - BRAND: the site itself (its name, links, chosen buttons, the way back, stop cards) and the
#   main line of a chart. Blue: it says nothing about good or bad, so it never competes with...
# - the status colours (STATUS_COLOR): green = on time, amber = early, red = late, on the stop
#   map. Kept for meaning only, never for decoration.
# - ON_TIME_LINE: the timetable itself (0 minutes) in charts and tables, and the printed
#   timetable's line on the prediction charts: a dashed dark grey line, a reference to read
#   against, not a result, so it carries no status colour.
# - ROUTE_COLOUR: route cards, a deep green (a route is a line through town, like a green
#   transit line on a map; stops, places, keep the site's blue). Darker and bluer than the
#   on-time green, and only ever a card's edge or a link's text, so it never reads as "on time".
#   Every link that opens a report card or another page (a table row's "Report →", a card's
#   arrow, a "… →" link) is the same green, whatever it opens (static/site.css).
# - LINE_COLOURS: other lines on one chart, in this fixed order (a categorical palette checked
#   for colour-blind separation): each line keeps its colour while it is shown.
BRAND = "#1f5f9e"
ROUTE_COLOUR = "#1d6b48"
LINE_COLOURS = ["#eb6834", "#1baf7a", "#eda100", "#e87ba4", "#008300", "#6250d6", "#e34948"]

# How many arrivals a number needs before the site shows it, the same everywhere: the typical
# bus (a median) from 5; the range 8 in 10 buses came in (the 10th to 90th percentile) from 10,
# below which it would be little more than the earliest and latest bus.
MIN_TYPICAL = 5
MIN_RANGE = 10


# ---------------------------------------------------------------- database ----


def require_db() -> None:
    if not DATABASE_URL:
        st.error("DATABASE_URL is not set. Run via `make app` so .env is loaded.")
        st.stop()


# stop names as people read them (shared with the plain report pages)
from eugene_bus_reliability import analytics  # noqa: E402
from eugene_bus_reliability.faq import CONTACT_EMAIL  # noqa: E402
from eugene_bus_reliability.names import (  # noqa: E402
    STOP_NAME_COLUMNS,
    clean_stop_name,
    stop_name_rule,  # noqa: F401 — used by app/selfcheck.py
)
from eugene_bus_reliability.signed import (  # noqa: E402
    SIGNED_COUNT_SUMS,
    signed_percentile,
)
from eugene_bus_reliability.stale_cache import StaleCache  # noqa: E402
from eugene_bus_reliability.stop_order import route_stop_order  # noqa: E402


def readable_stop_names(df: pd.DataFrame) -> pd.DataFrame:
    for col in STOP_NAME_COLUMNS:
        if col in df.columns:
            df[col] = df[col].map(
                lambda v: (
                    v
                    if v is None or (isinstance(v, float) and math.isnan(v))
                    else clean_stop_name(v)
                )
            )
    return df


_SEARCH_FILLER = {
    "north",
    "south",
    "east",
    "west",
    "northeast",
    "northwest",
    "southeast",
    "southwest",
    "of",
    "at",
    "and",
    "&",
    "side",
    "the",
    "near",
    "street",
    "st",
    "ave",
    "avenue",
    "stop",
    "(west",
    "(east",
    "(north",
    "(south",
    "side)",
}


def search_stops(query: str, limit: int = 12) -> pd.DataFrame:
    """Stops matching a typed search: a sign number or stop id, or all the words given."""
    fv = current_fv()
    text = query.strip()
    words = [w.strip("()") for w in text.split()]
    words = [w for w in words if w and w.lower() not in _SEARCH_FILLER]
    name_clause = " and ".join(["s.stop_name ilike %s"] * len(words)) or "false"
    return q(
        f"""
        select s.stop_id, s.stop_code, s.stop_name from gtfs.stops s
        where s.feed_version_id = {fv} and s.location_type = 0
          and (ltrim(s.stop_code, '0') = ltrim(%s, '0') or s.stop_id = %s or ({name_clause}))
        order by length(s.stop_name), s.stop_name limit {int(limit)}
        """,
        (text, text, *[f"%{w}%" for w in words]),
    )


# Every query the pages run, with how long it took: app/selfcheck.py reports the slowest per
# page, and any over SLOW_QUERY_SECONDS is logged (the dump's LOG LINES section shows it).
QUERY_LOG: list[tuple[float, str]] = []
SLOW_QUERY_SECONDS = 1.0


def _query_label(sql: str) -> str:
    return " ".join(sql.split())[:110]


# Open database connections kept for reuse: a new connection costs a login (password hashing
# and a server process) every time, and a page runs a dozen or more queries.
_POOL: queue.LifoQueue = queue.LifoQueue(maxsize=6)


def _connection() -> tuple[psycopg.Connection, bool]:
    """An open connection, and whether it is a kept one."""
    while True:
        try:
            conn = _POOL.get_nowait()
        except queue.Empty:
            return psycopg.connect(DATABASE_URL, connect_timeout=5), False
        if not conn.closed and conn.info.transaction_status == psycopg.pq.TransactionStatus.IDLE:
            return conn, True
        conn.close()


def _went_away(conn: psycopg.Connection, kept: bool, exc: BaseException) -> bool:
    """Did a kept connection turn out to be one the database had closed from its side while
    it waited here (the database restarted)? That shows only when it is next used; the query
    can then be asked again on another connection. Without this, the six kept connections
    each failed one query after a restart of the database. (A query the database cut off for
    taking too long leaves its connection open, and is not asked again.)"""
    return kept and isinstance(exc, psycopg.OperationalError) and conn.closed


def _release(conn: psycopg.Connection) -> None:
    try:
        _POOL.put_nowait(conn)
    except queue.Full:
        conn.close()


# How many queries the site runs at once, over all visitors. A page's cards ask side by side
# (section, below), and on a small server a burst of queries all slow each other down, toward
# the 20 s limit on any one of them (sql/schema/030_roles.sql); the rest wait their turn here,
# which doesn't count against that limit.
#
# Two queues. The queries on the analysis tables (marts, intermediate, staging) are the heavy
# ones: on a page nobody has opened lately several take 2 to 6 s each. Everything else is
# light: the live feed (rt.*), the timetable (gtfs.*), and the small questions every page
# asks first (is there a newer analysis build, a newer schedule, is the feed alive). With
# one queue for all, a page whose results were all in memory still stood empty for seconds:
# its first small question waited behind another visitor's three slow queries.
_DB_SLOTS = threading.BoundedSemaphore(int(os.environ.get("DB_CONCURRENCY", "3")))
_LIGHT_SLOTS = threading.BoundedSemaphore(int(os.environ.get("DB_CONCURRENCY_LIGHT", "3")))
_HEAVY = re.compile(r"\b(?:from|join)\s+(?:marts|intermediate|staging)\.", re.IGNORECASE)
# What the section being drawn has asked the database so far: [queries, seconds they took,
# seconds waiting for a turn], for the line a slow redraw leaves in the log (_section).
_ASKED: contextvars.ContextVar[list | None] = contextvars.ContextVar("_ASKED", default=None)


def _run(sql: str, params: tuple = ()) -> pd.DataFrame:
    """Run one read-only query and return a DataFrame (no caching)."""
    asked_at = time.monotonic()
    with _DB_SLOTS if _HEAVY.search(sql) else _LIGHT_SLOTS:
        t0 = time.monotonic()
        while True:
            conn, kept = _connection()
            try:
                with conn.transaction(), conn.cursor() as cur:
                    cur.execute("SET TRANSACTION READ ONLY")
                    cur.execute(sql, params)
                    cols = [d.name for d in cur.description]
                    rows = cur.fetchall()
                break
            except BaseException as exc:
                again = _went_away(conn, kept, exc)
                conn.close()  # a failed or interrupted connection is not reused
                if not again:
                    raise
        _release(conn)
    df = readable_stop_names(pd.DataFrame(rows, columns=cols))
    seconds = time.monotonic() - t0
    asked = _ASKED.get()
    if asked is not None:
        asked[0] += 1
        asked[1] += seconds
        asked[2] += t0 - asked_at
    QUERY_LOG.append((seconds, _query_label(sql)))
    del QUERY_LOG[:-500]
    if seconds > SLOW_QUERY_SECONDS:
        print(f"WARNING slow query {seconds:.1f} s: {_query_label(sql)}", flush=True)
    return df


@st.cache_data(ttl=30, show_spinner=False)
def build_marker() -> str:
    """When the latest analysis build finished. Everything the pages read from the analysis
    changes only then, so that is the version its query results are kept under."""
    try:
        df = _run("select max(finished_at)::text as at from analytics.build_log")
        return str(df["at"][0])
    except psycopg.Error:
        return ""


@st.cache_data(ttl=300, show_spinner=False)
def schedule_marker() -> str:
    """The newest schedule loaded, and today's service date. Queries that read only the
    schedule (gtfs.*) change when LTD publishes a new one, and a few of them with the day (which
    services run in the coming days)."""
    try:
        df = _run("select max(feed_version_id)::text as fv from gtfs.feed_version")
        return f"{df['fv'][0]} {service_today()}"
    except psycopg.Error:
        return ""


_RAW_TABLES = re.compile(r"\brt\.")
_ANALYSIS_TABLES = re.compile(r"\b(?:marts|intermediate|staging|analytics)\.")
_SCHEDULE_TABLES = re.compile(r"\bgtfs\.")


def _schedule_only(sql: str) -> bool:
    """Does a query read the schedule (gtfs.*) and nothing an analysis build changes?"""
    return bool(_SCHEDULE_TABLES.search(sql)) and not _ANALYSIS_TABLES.search(sql)


@st.cache_data(ttl=60, show_spinner=False)
def _q_raw(sql: str, params: tuple) -> pd.DataFrame:
    return _run(sql, params)


# The results of the queries visitors have asked for in the last day, each kept with the
# version of the data it was computed from: the analysis build (build_marker) or, for a query
# on the schedule alone, the schedule and the day (schedule_marker). A result from before the
# latest build is still shown (for up to 40 minutes) while refresh_queries() recomputes it, so
# a visitor waits for the database only on a question nobody has asked lately. See
# eugene_bus_reliability/stale_cache.py.
KEEP_QUERIES_HOURS = 24
REFRESH_MAX_QUERIES = 400  # per build, most recently used first
KEEP_QUERIES_MB = 150  # the site's container is limited to 700 MB (docker-compose.yml)


def _frame_bytes(df: pd.DataFrame) -> int:
    return int(df.memory_usage(index=True, deep=True).sum())


_BUILT = StaleCache(
    max_entries=3000,
    max_stale_s=40 * 60,
    max_unused_s=KEEP_QUERIES_HOURS * 3600,
    max_size=KEEP_QUERIES_MB * 2 // 3 * 1_000_000,
    size_of=_frame_bytes,
)
_SCHEDULE = StaleCache(
    max_entries=1500,
    max_stale_s=3600,
    max_unused_s=KEEP_QUERIES_HOURS * 3600,
    max_size=KEEP_QUERIES_MB // 3 * 1_000_000,
    size_of=_frame_bytes,
)
_REFRESH = threading.Event()  # set when a visitor was given a result that is behind


def _kept(sql: str) -> tuple[StaleCache, str]:
    """The cache a query's result is kept in, and the version of the data it reads now."""
    if _schedule_only(sql):
        return _SCHEDULE, schedule_marker()
    return _BUILT, build_marker()


def _key(sql: str, params) -> tuple:
    """A query and its parameters as a dictionary key (a list parameter, as arrays are passed,
    can't be one as it is)."""

    def frozen(v):
        return tuple(frozen(x) for x in v) if isinstance(v, (list, tuple)) else v

    return sql, frozen(params)


def q(sql: str, params: tuple = ()) -> pd.DataFrame:
    """Run a read-only query and return a DataFrame. Queries on the raw realtime tables (rt.*)
    are cached for 60 s; the rest are kept from build to build (_BUILT and _SCHEDULE, above)."""
    if _RAW_TABLES.search(sql):
        return _q_raw(sql, params)
    cache, version = _kept(sql)
    key = _key(sql, params)
    hit = cache.get(key, version)
    if hit is None:
        with cache.computing(key):
            hit = cache.get(key, version)  # another visitor may have just computed it
            if hit is None:
                df = _run(sql, params)
                cache.put(key, version, df, extra=(sql, params))
                return df.copy()
    df, current = hit
    if not current:
        _REFRESH.set()
    return df.copy()  # callers add columns; the kept result must stay as computed


def clear_query_cache() -> None:
    """Forget every kept result (app/selfcheck.py times the pages with nothing cached)."""
    _BUILT.clear()
    _SCHEDULE.clear()
    st.cache_data.clear()


def refresh_queries() -> None:
    """Forever, in a background thread: bring the kept results up to the latest analysis build
    (and schedule), one at a time so the database keeps room for visitors. For each build:
    first, and without limit, the results a visitor has been shown from the earlier build
    since it landed; then the most recently used of the rest, up to REFRESH_MAX_QUERIES (the
    others are computed when someone next asks). It wakes when a visitor was given a result
    that is behind, and every 20 s to notice a new build itself. Started once per server by
    streamlit_app.py."""
    load_query_list()
    if len(_BUILT) or len(_SCHEDULE):  # a restarted site: compute the saved list at once
        _REFRESH.set()
    seen: dict[int, tuple[str, float, int]] = {}  # per cache: build, when noticed, budget left
    while True:
        _REFRESH.wait(timeout=20)
        _REFRESH.clear()
        try:
            t0, n = time.monotonic(), 0
            for cache, marker_now in ((_BUILT, build_marker), (_SCHEDULE, schedule_marker)):
                marker = marker_now()
                if not marker:
                    continue
                if seen.get(id(cache), ("",))[0] != marker:
                    seen[id(cache)] = (marker, time.time(), REFRESH_MAX_QUERIES)
                _, since, left = seen[id(cache)]
                asked = cache.outdated(marker, used_since=since)
                rest = [
                    x for x in cache.outdated(marker, limit=left + len(asked)) if x not in asked
                ]
                for i, (key, (sql, params)) in enumerate(asked + rest[:left]):
                    if marker_now() != marker:  # a newer build landed meanwhile: start over
                        _REFRESH.set()
                        break
                    try:
                        cache.put(key, marker, _run(sql, params))
                        n += 1
                    except Exception:  # noqa: BLE001 — one failing query must not stop the rest
                        cache.failed(key, marker)
                    if i >= len(asked):
                        left -= 1
                    time.sleep(0.05)
                seen[id(cache)] = (marker, since, left)
            if n:
                save_query_list()
                print(
                    f"query refresher: {n} results brought up to date "
                    f"in {time.monotonic() - t0:.0f} s; {len(_BUILT) + len(_SCHEDULE)} kept, "
                    f"{(_BUILT.size() + _SCHEDULE.size()) / 1e6:.0f} MB",
                    flush=True,
                )
        except Exception:  # noqa: BLE001 — try again at the next wake
            pass


# The queries kept, saved to disk (WARM_FILE, on a volume the site keeps across updates), so a
# restarted site computes them at once instead of making the first visitors wait for each.
WARM_FILE = os.environ.get("WARM_FILE", "")


def save_query_list() -> None:
    if not WARM_FILE:
        return
    try:
        tmp = WARM_FILE + ".tmp"
        with open(tmp, "wb") as f:
            pickle.dump(
                [(extra, used) for c in (_BUILT, _SCHEDULE) for _, extra, used in c.used()], f
            )
        os.replace(tmp, WARM_FILE)
    except Exception:  # noqa: BLE001 — a nicety: the site works without it
        pass


def load_query_list() -> None:
    if not WARM_FILE or not os.path.exists(WARM_FILE):
        return
    try:
        with open(WARM_FILE, "rb") as f:
            saved = pickle.load(f)  # noqa: S301 — written by this app, on its own volume
        # a list of ((sql, params), last used); before this cache, a dict keyed by the query
        items = saved.items() if isinstance(saved, dict) else saved
        for (sql, params), used in items:
            cache = _SCHEDULE if _schedule_only(sql) else _BUILT
            cache.remember(_key(sql, params), (sql, params), used)
    except Exception:  # noqa: BLE001
        pass


_REFRESHER: list[threading.Thread] = []
_REFRESHER_LOCK = threading.Lock()


def start_query_refresher() -> threading.Thread:
    """Start refresh_queries() once per server process."""
    with _REFRESHER_LOCK:
        if not _REFRESHER:
            t = threading.Thread(target=refresh_queries, name="query-refresher", daemon=True)
            t.start()
            _REFRESHER.append(t)
        return _REFRESHER[0]


@st.cache_data(ttl=10, show_spinner=False)
def q_live(sql: str, params: tuple = ()) -> pd.DataFrame:
    """Same as q() with a 10 s cache, for parts of the page that refresh themselves."""
    return _run(sql, params)


# ------------------------------------------------------- cards and how they load ----


def card(key: str | None = None):
    """A bordered section that the site's CSS draws as a white card (static/site.css styles
    the st-key-card_ class). The key, unless given, comes from the calling line, so it is
    unique and stable."""
    if key is None:
        caller = sys._getframe(1)
        name = re.sub(r"[^A-Za-z0-9]", "", Path(caller.f_code.co_filename).stem)
        key = f"{name}_{caller.f_lineno}"
    return st.container(border=True, key=f"card_{key}")


# ------------------------------------------------- sections that load on their own ----
# Every card on a page is a section() of its own. The page's script draws the title, the
# filters and each card's frame at once; the cards then fetch their numbers side by side and
# fill in as each is ready, instead of the whole page waiting on its slowest query. A choice
# made inside a card (another route, another stop) redraws that card alone.
class PageRun:
    """One full draw of a page. The page's own script ends while its sections are still
    loading, so the draw is timed to when the last of them has finished (log_page_view)."""

    def __init__(self) -> None:
        self.t0 = time.monotonic()
        self.t_end: float | None = None
        self.finished = threading.Event()
        self._lock = threading.Lock()
        self._open = 0
        self._script_done = False

    def opened(self) -> None:
        with self._lock:
            self._open += 1

    def closed(self) -> None:
        with self._lock:
            self._open -= 1
            self._check()

    def script_done(self) -> None:
        with self._lock:
            self._script_done = True
            self._check()

    def _check(self) -> None:
        if self._script_done and self._open <= 0 and not self.finished.is_set():
            self.t_end = time.monotonic()
            self.finished.set()

    def milliseconds(self) -> int:
        return int(1000 * ((self.t_end or time.monotonic()) - self.t0))


# Set by a section once it has put its frame and its placeholder on the page (loading()).
_PLACED: contextvars.ContextVar[threading.Event | None] = contextvars.ContextVar(
    "_PLACED", default=None
)
# How long the page's script waits for that before it starts the next section. Placing takes
# a few milliseconds; a section that is still queued behind the others when the time is up
# simply arrives when it arrives, as before.
PLACE_WAIT_S = 0.05
# A section that redraws on its own (a route or stop chosen in it, or a live part's check)
# and takes this long leaves a line in the log saying where the time went.
SLOW_REDRAW_SECONDS = 2.0
_SLOW_REDRAW_SAID: dict[str, float] = {}  # per section, when it last left that line

# What a visitor is shown in place of a section, or of the rest of a page, that failed
# (app/ready.py knows either by "couldn't be loaded just now", static/seen.js by the
# st-key-failed_ of its box).
SECTION_FAILED = "This part of the page couldn't be loaded just now. Reload the page to try again."
PAGE_FAILED = "This page couldn't be loaded just now. Reload it in a minute to try again."


def _failed(what: str, name: str, exc: Exception, shown: str) -> None:
    from streamlit import runtime

    if not runtime.exists():
        raise exc
    print(f"ERROR {what} {name} failed: {type(exc).__name__}: {exc}"[:400], flush=True)
    traceback.print_exception(exc)
    sys.stderr.flush()
    with contextlib.suppress(Exception):
        st.container(key=f"failed_{name}_{uuid.uuid4().hex[:8]}").error(shown)


def section_failed(name: str, exc: Exception) -> None:
    """A section raised an error (a query cut off by the database's time limit during a busy
    update, a connection lost): the visitor gets one calm line where the section would be, and
    the log gets the error and where it came from (`make fetch-dump` lists such lines). Left
    to Streamlit, the visitor got a red box with the Python traceback, file paths and the
    query. In a test or app/selfcheck.py, where nobody is being shown anything, the error is
    raised as it is."""
    _failed("section", name, exc, SECTION_FAILED)


def page_failed(name: str, exc: Exception) -> None:
    """The same for an error outside any section (the database can't be reached at all, or a
    page's first question to it fails): the line stands where the page stopped."""
    _failed("page", name, exc, PAGE_FAILED)


def _section(func, run_every: str | None = None, key: str | None = None):
    """func as a fragment that loads beside the others on a page's first draw, counted in the
    PageRun it was started in. The page's script goes on to the next part once this one has
    its frame and placeholder on the page (or after PLACE_WAIT_S): the sections start a few
    milliseconds apart, and without the wait a card further down could arrive first, sit
    where this one belongs for a few frames and then be pushed down by it. key: a name by
    which a control in another section can have this one drawn again (st.rerun)."""

    @functools.wraps(func)
    def body(*args, _run: PageRun | None = None, _placed: threading.Event | None = None, **kwargs):
        token = _PLACED.set(_placed)
        alone = _run is None or _run.finished.is_set()  # not part of the page's own draw
        asked = [0, 0.0, 0.0]
        asked_token = _ASKED.set(asked)
        t0 = time.monotonic()
        try:
            func(*args, **kwargs)
        except Exception as exc:  # noqa: BLE001 — the visitor gets a line, the log the error
            section_failed(func.__name__, exc)
        finally:
            _ASKED.reset(asked_token)
            _PLACED.reset(token)
            if _placed is not None:
                _placed.set()
            if _run is not None:
                _run.closed()  # (again when it redraws alone later: the run is long over)
            seconds = time.monotonic() - t0
            said = _SLOW_REDRAW_SAID.get(func.__name__, 0.0)
            # (a live part checks every few seconds: one line a minute says enough)
            if alone and seconds > SLOW_REDRAW_SECONDS and t0 - said > 60:
                _SLOW_REDRAW_SAID[func.__name__] = t0
                print(
                    f"WARNING slow redraw {seconds:.1f} s: {func.__name__}: {asked[0]} queries "
                    f"took {asked[1]:.1f} s, after {asked[2]:.1f} s waiting for a turn at the "
                    f"database; the rest is the site's own work",
                    flush=True,
                )

    fragment = st.fragment(body, run_every=run_every, parallel=True, key=key)

    @functools.wraps(func)
    def start(*args, **kwargs):
        run = st.session_state.get("_page_run")
        if run is not None:
            run.opened()
        placed = threading.Event()
        out = fragment(*args, _run=run, _placed=placed, **kwargs)
        placed.wait(PLACE_WAIT_S)
        return out

    return start


def section(func=None, *, key: str | None = None):
    """Decorator: a card (or other part of a page) that loads on its own. On the page's first
    draw it runs beside the others; after that it redraws alone when a control inside it
    changes, and with the rest when the page's filters change. With a key, a control in
    another section can have it drawn again too (the cards that share the page's choice of
    route and stop: scope_picker)."""
    if func is None:
        return functools.partial(_section, key=key)
    return _section(func, key=key)


def start_page_run() -> PageRun:
    """Called by streamlit_app.py before a page's script runs."""
    run = st.session_state["_page_run"] = PageRun()
    st.session_state["_scope_cards"] = set()  # filled as the page's cards are drawn
    return run


def page_changed(page_key: tuple) -> None:
    """Called by streamlit_app.py at the start of every full run with what the page is (its
    address, and the stop or route it is about): on a new page, every part is drawn for the
    first time, so loading() holds its place with a placeholder."""
    if st.session_state.get("_drawn_page") != page_key:
        st.session_state["_drawn_page"] = page_key
        st.session_state["_drawn"] = set()
        # and no route or stop has been chosen in its cards yet (scope_picker)
        st.session_state.pop("_scope_route", None)
        st.session_state.pop("_scope_stop", None)


def warm_up() -> None:
    """One of each kind of control the site uses, out of sight above every page (the
    st-key-warm_up rule in static/site.css). The first time a kind of control is drawn after
    the site has loaded, Streamlit fetches the code for it and puts a grey bar of another
    height in its place meanwhile. Drawn here while the first page loads, none is new when a
    later page needs it. Called by streamlit_app.py before the page."""
    with st.container(key="warm_up"):
        st.pills("-", ["-"], key="_warm_pills", label_visibility="collapsed")
        st.selectbox("-", ["-"], key="_warm_select", label_visibility="collapsed")
        st.text_input("-", key="_warm_text", label_visibility="collapsed")
        st.button("-", key="_warm_button")
        st.page_link("views/overview.py", label="-")
        st.expander("-")
        st.metric("-", "-")


@contextlib.contextmanager
def loading(key: str, height: int):
    """`with loading("stop_chart", 400): ...fetch and draw...` Says that a chart or table is on
    its way. The first time it is drawn on a page, a grey placeholder of its height stands
    in its place from the first moment until all of it is ready, so the visitor sees
    something is coming and the page doesn't jump when it arrives. When it is drawn again
    (another period, another route), what it showed stays, dimmed, until the new content
    replaces it (the [data-stale] rule in static/site.css). key: unique on the page; height:
    that of the finished content, as near as can be said beforehand. Whatever the block
    fetches, it fetches inside: a query before it would leave nothing holding the place.

    The placeholder and the content share one place (the hold_ rules in static/site.css), so
    the part is as tall as the taller of the two and never the two together. When the block
    ends, the placeholder stays in the page under another name (rest_), out of the layout:
    the first time a kind of element is drawn after the site has loaded (a chart, a number
    tile, a table), Streamlit fetches the code for it and shows a thin grey bar of its own
    meanwhile, and without the placeholder the part shrank to that bar and grew back. The
    styles bring it back for exactly that moment. Which of the two shows is marked on the
    part by static/hold.js, in the browser; a part with no mark shows its content. Both are
    in the same slots on every draw, because Streamlit matches a redraw to what is on the
    page by position."""
    drawn = st.session_state.setdefault("_drawn", set())
    first = key not in drawn
    with st.container(key=f"hold_{key}"):
        slot = st.empty()
        if first:
            slot.container(key=f"wait_{key}").skeleton(height=height)
        placed = _PLACED.get()
        if placed is not None:
            placed.set()  # the page's script may start the next section (_section)
        try:
            with st.container(key=f"body_{key}"):
                yield
            drawn.add(key)
        finally:
            if first:
                with contextlib.suppress(Exception):
                    slot.container(key=f"rest_{key}").skeleton(height=height)


# Every live view shows the data "as of" the newest message (data_now), not the wall clock,
# so a page changes only when new data arrives, at the moment the countdown resets. A live part
# of a page (live(), below) asks the server for new data every LIVE_CHECK_SECONDS; LTD's feed
# changes about every POLL_SECONDS, so asking more often only redraws the same thing.
POLL_SECONDS = 30
LIVE_CHECK_SECONDS = 5


@st.cache_data(ttl=1, show_spinner=False)
def live_marker() -> dict:
    """Id and arrival time of the newest realtime message stored."""
    row = _run(
        """
        with recent as (
            select fetch_id, fetched_at from rt.fetch
            where feed = 'vehicle_positions' and fetched_at > now() - interval '1 day'
            order by fetched_at desc limit 6
        )
        select (select max(fetch_id) from rt.fetch
                where feed in ('vehicle_positions', 'trip_updates')
                  and fetched_at > now() - interval '1 day') as fid,
               (select max(fetched_at) from rt.fetch
                where feed in ('vehicle_positions', 'trip_updates')
                  and fetched_at > now() - interval '1 day') as at,
               (select percentile_cont(0.5) within group (order by gap) from (
                    select extract(epoch from fetched_at - lag(fetched_at) over (order by fetched_at)) as gap
                    from recent) g where gap is not null) as gap_s
        """
    ).iloc[0]
    gap = row["gap_s"]
    return {
        "fid": None if pd.isna(row["fid"]) else int(row["fid"]),
        "at": row["at"],
        # the poller's actual rhythm (normally ~30 s), measured from the last few messages
        "interval": float(gap)
        if gap is not None and not pd.isna(gap) and 5 < gap < 120
        else POLL_SECONDS,
    }


def data_now() -> pd.Timestamp:
    """The time live views are drawn 'as of': when the newest message arrived (UTC)."""
    m = live_marker()
    if m["at"] is None or pd.isna(m["at"]):
        return pd.Timestamp.now(tz="UTC")
    return pd.Timestamp(m["at"]).tz_convert("UTC")


@st.cache_data(ttl=600, show_spinner=False)
def q_fresh(sql: str, params: tuple = (), marker: int | None = None) -> pd.DataFrame:
    """q() for live data, re-run only when `marker` (live_marker()['fid']) changes."""
    return _run(sql, params)


def _countdown_html() -> str:
    m = live_marker()
    if m["at"] is None or pd.isna(m["at"]):
        return (
            "<div class='ebw-live'><span class='ebw-live-h' style='color:#b35c00'>"
            "Live · waiting for the first message from LTD's feed</span></div>"
        )
    at = pd.Timestamp(m["at"])
    now = pd.Timestamp.now(tz="UTC")
    # The countdown reaches 0 when the page is expected to show the next data: one poll interval
    # after the last message, plus the page's pickup delay (it checks every LIVE_CHECK_SECONDS).
    period = m["interval"] + LIVE_CHECK_SECONDS / 2 + 0.5
    due = at + pd.Timedelta(seconds=period)
    left = int((due - now).total_seconds())
    done = max(0.0, min(100.0, 100 * (now - at).total_seconds() / period))

    def local(t: pd.Timestamp) -> str:
        return (
            t.tz_convert(LOCAL_TZ).strftime("%-I:%M:%S %p").replace("AM", "am").replace("PM", "pm")
        )

    if left > 0:
        headline, colour = f"Next update in {left} s", BRAND
    elif left > -60:
        headline, colour = "Updating…", BRAND
    else:  # well past due: say so plainly instead of sitting at 'Updating…'
        headline, colour = (
            f"No new data from LTD for {int((now - at).total_seconds() // 60)} min",
            "#b35c00",
        )

    def ms(t: pd.Timestamp) -> int:
        return int(t.timestamp() * 1000)

    # Drawn here as it stands now; from then on the visitor's browser counts down by itself
    # (the ticker in static/site.js reads the times below), so an open page doesn't ask the
    # server for a new line every second. data-now lets it allow for a browser clock that is
    # off. The ring is CSS, not SVG: st.html's sanitiser removes inline SVG.
    return (
        f"<div class='ebw-live' data-at='{ms(at)}' data-due='{ms(due)}' data-now='{ms(now)}' "
        f"style='--c:{colour};--done:{done:.1f}%'>"
        "<span class='ebw-ring'></span>"
        f"<span class='ebw-live-h'>{headline}</span>"
        f"<span class='ebw-live-s'>LTD data from {local(at)} · next update due about "
        f"{local(due)}</span></div>"
    )


def live_status_line() -> None:
    """A compact countdown to LTD's next update (a filling ring) and the time of the data."""
    st.html(_countdown_html())


def live(func=None, *, every: int = LIVE_CHECK_SECONDS):
    """Decorator: a part of a page that redraws itself as LTD's data arrives, checking every
    `every` seconds (its queries are cached until the data changes, so a check that finds
    nothing new costs no database work). On the page's first draw it loads beside the other
    sections (section()). Its container's key (st-key-live_...) keeps it from dimming while it
    redraws (static/site.css)."""

    def decorate(f):
        @functools.wraps(f)
        def body(*args, **kwargs):
            with st.container(key=f"live_{f.__name__}"):
                f(*args, **kwargs)

        return _section(body, run_every=f"{every}s")

    return decorate if func is None else decorate(func)


def stop_link(stop_id, name=None) -> str | None:
    """The address of a stop's report card. With a name: for a LinkColumn, which shows the
    text after the #."""
    if stop_id is None or pd.isna(stop_id):
        return None
    href = f"/stops?stop={quote(str(stop_id))}"
    return href if name is None else f"{href}#{'' if pd.isna(name) else name}"


def route_link(route_id) -> str | None:
    """The address of a route's report card."""
    if route_id is None or pd.isna(route_id):
        return None
    return f"/route?route={quote(str(route_id))}"


# Links that open another page (a route's or a stop's report card) look like cards with an
# arrow, never like the rounded buttons that change what the current page shows. Route cards
# are edged in green, stop cards in blue, the same on every page; the arrow is the links'
# green. The cards fill whole rows: 7 routes a row on a computer (LTD's 28 routes make 4 full
# rows), 4 stops (12 busy stops, 3 rows). Styled by the ebw-tile rules in static/site.css.
ROUTE_TILE_COLOUR = ROUTE_COLOUR
STOP_TILE_COLOUR = BRAND


def with_filters(href: str, qs: str) -> str:
    """A link with the page's filter query added (before any #section it opens at)."""
    if not qs:
        return href
    path, hash_, frag = href.partition("#")
    return path + ("&" if "?" in path else "?") + qs + hash_ + frag


def nav_tiles(items: list[tuple[str, str]], kind: str) -> None:
    """Cards that each open another page: (href, inner HTML), kind 'route' or 'stop'. The
    page's period and days filters go along."""
    qs = filter_query()
    edge = ROUTE_TILE_COLOUR if kind == "route" else STOP_TILE_COLOUR
    tiles = "".join(
        f"<a class='ebw-tile' target='_self' title='Open the report card' "
        f"href='{html_escape(with_filters(href, qs))}'>"
        f"<span>{inner}</span><span class='ebw-go'>→</span></a>"
        for href, inner in items
    )
    st.html(f"<div class='ebw-tiles {kind}' style='--edge:{edge}'>{tiles}</div>")


def route_tiles(routes: pd.DataFrame) -> None:
    """A compact card per route (route_id, route_short_name, and route_long_name if known),
    each opening that route's report card."""
    names = routes["route_long_name"] if "route_long_name" in routes else [""] * len(routes)
    nav_tiles(
        [
            (
                f"/route?route={quote(str(rid))}",
                f"<b>Route {html_escape(str(short))}</b>"
                + (
                    f"<small>{html_escape(long)}</small>"
                    if isinstance(long, str) and long and long != str(short)
                    else "<small>&nbsp;</small>"
                ),
            )
            for rid, short, long in zip(
                routes["route_id"], routes["route_short_name"], names, strict=False
            )
        ],
        "route",
    )


def stop_tiles(stops: pd.DataFrame, show_code: bool = True) -> None:
    """A one-line card per stop (stop_id, stop_name, stop_code): its name and sign number, each
    opening that stop's report card."""
    nav_tiles(
        [
            (
                f"/stops?stop={quote(str(r.stop_id))}",
                f"<span class='ebw-one'><b>{html_escape(str(r.stop_name))}</b>"
                + (
                    f" <span class='ebw-code'>· #{html_escape(str(r.stop_code))}</span>"
                    if show_code and r.stop_code
                    else ""
                )
                + "</span>",
            )
            for r in stops.itertuples()
        ],
        "stop",
    )


def back_button(label: str, page: str | None = None, on_click=None) -> None:
    """The way back from a report card to the list of every route or stop: an outlined button
    above the title (styled by its st-key-backlink container in static/site.css). A page link
    when the list is another page, a button (with on_click) when it is the same page."""
    with st.container(key=f"backlink_{re.sub(r'[^a-z]', '', label.lower())}"):
        if page:
            st.page_link(page, label=label)
        else:
            st.button(label, on_click=on_click)


# The site's two measures of reliability, everywhere the same words (RANGE_HELP is below):
#   Typical bus    — the median minutes behind the timetable (negative = early)
#   8 in 10 buses  — the 10th to 90th percentile of the same, as a range
TYPICAL_HELP = "Median minutes behind the timetable: half the buses were later than this, half earlier. Negative = early."


def col_stop(label: str = "Stop"):
    return st.column_config.LinkColumn(
        label, display_text=r"#(.*)$", help="Opens this stop's page (in a new tab)."
    )


HONEST_MIN_N = 50
HORIZON_BANDS = (1, 3, 6, 10, 15, 20)  # else 30; must match the dbt macro horizon_band()


def horizon_band(minutes: float) -> int:
    for b in HORIZON_BANDS:
        if minutes <= b:
            return b
    return 30


def day_part(hour: int) -> str:
    return (
        "morning"
        if hour < 9
        else "midday"
        if hour < 15
        else "afternoon"
        if hour < 19
        else "evening"
    )


@st.cache_data(ttl=300, show_spinner=False)
def error_ranges() -> dict:
    """{(route_id|None, day_part|None, is_timepoint, band): (p10, p50, p90) seconds}."""
    if not marts_ready():
        return {}
    exists = q("select to_regclass('marts.mart_prediction_error_ranges') is not null as ok")
    if not bool(exists["ok"][0]):
        return {}
    df = q(
        "select * from marts.mart_prediction_error_ranges where n_predictions >= %s",
        (HONEST_MIN_N,),
    )
    return {
        (
            None if pd.isna(r.route_id) else r.route_id,
            None if pd.isna(r.day_part) else r.day_part,
            bool(r.is_timepoint),
            int(r.horizon_band),
        ): (r.p10_error_s, r.p50_error_s, r.p90_error_s)
        for r in df.itertuples()
    }


def add_honest_columns(
    df: pd.DataFrame, minutes: str, route_id: str, is_timepoint: str
) -> pd.DataFrame:
    """Adds likely_min (LTD's time + the usual error) and usual_range ('6–9 min', the 8-in-10
    range) to rows with a minutes-until column. Empty where there's no history yet."""
    ranges = error_ranges()
    part = day_part(now_local().hour)
    likely, text = [], []
    for m, rid, tp in zip(df[minutes], df[route_id], df[is_timepoint], strict=False):
        if m is None or pd.isna(m):
            likely.append(None)
            text.append("")
            continue
        band, tpb = (
            horizon_band(float(m)),
            bool(tp) if tp is not None and not pd.isna(tp) else False,
        )
        hit = (
            ranges.get((rid, part, tpb, band))
            or ranges.get((rid, None, tpb, band))
            or ranges.get((None, None, tpb, band))
        )
        if not hit:
            likely.append(None)
            text.append("")
            continue
        p10, p50, p90 = (float(v) / 60 for v in hit)
        likely.append(round(max(0.0, float(m) + p50)))
        lo_m, hi_m = max(0, round(float(m) + p10)), max(0, round(float(m) + p90))
        text.append(f"{lo_m} min" if lo_m == hi_m else f"{lo_m}–{hi_m} min")
    out = df.copy()
    out["likely_min"] = likely
    out["usual_range"] = text
    return out


def col_likely(label: str = "Likely in"):
    return st.column_config.NumberColumn(
        label,
        format="%.0f min",
        help="LTD's prediction corrected by how far off its predictions have usually been "
        "(same route, time of day, kind of stop and minutes ahead).",
    )


def col_usual(label: str = "8 in 10 buses"):
    return st.column_config.TextColumn(
        label, help="In past data, 8 buses in 10 arrived within this range."
    )


def hex_to_rgb(h: str) -> list[int]:
    h = h.lstrip("#")
    return [int(h[i : i + 2], 16) for i in (0, 2, 4)]


@st.cache_data(ttl=300, show_spinner=False)
def marts_ready() -> bool:
    """Has the analysis been built at least once?"""
    return bool(q("select to_regclass('marts.fct_stop_events') is not null as ok")["ok"][0])


@st.cache_data(ttl=300, show_spinner=False)
def current_fv() -> int:
    """feed_version_id of the schedule in force on today's service date (rolls over at 3 am)."""
    if marts_ready():
        df = q(
            "select feed_version_id from intermediate.int_feed_version_by_date "
            "where service_date = ((now() at time zone %s) - interval '3 hours')::date",
            (LOCAL_TZ,),
        )
        if not df.empty:
            return int(df["feed_version_id"][0])
    df = q("select coalesce(max(feed_version_id), 0) as fv from gtfs.feed_version")
    return int(df["fv"][0])


@st.cache_data(ttl=15, show_spinner=False)
def feed_status() -> dict:
    """Facts about LTD's live feed right now; see explain_feed()."""
    row = q(
        """
        with latest as (
            select distinct on (feed) feed::text as feed, fetched_at, entity_count
            from rt.fetch
            where feed in ('vehicle_positions', 'trip_updates') and fetched_at > now() - interval '2 days'
            order by feed, fetched_at desc
        )
        select
          (select extract(epoch from now() - max(fetched_at)) from latest) as s_since_message,
          (select coalesce(sum(entity_count), 0) from latest) as entities_in_latest,
          (select max(fetched_at) from rt.fetch
            where feed = 'vehicle_positions' and entity_count > 0
              and fetched_at > now() - interval '2 days') as last_nonempty_at
        """
    ).iloc[0]
    scheduled = None
    if marts_ready():
        scheduled = int(
            q(
                """
                select count(*) as n from intermediate.int_scheduled_stop_events
                where scheduled_arrival between now() - interval '10 minutes' and now() + interval '10 minutes'
                """
            )["n"][0]
        )
    return {
        "s_since_message": None
        if pd.isna(row["s_since_message"])
        else float(row["s_since_message"]),
        "entities_in_latest": int(row["entities_in_latest"] or 0),
        "last_nonempty_at": None if pd.isna(row["last_nonempty_at"]) else row["last_nonempty_at"],
        "scheduled_stop_events_now": scheduled,
    }


def explain_feed() -> tuple[str, str] | None:
    """(level, message) when the live feed has a problem worth telling visitors; else None."""
    s = feed_status()
    if s["s_since_message"] is None or s["s_since_message"] > 600:
        when = "never" if s["s_since_message"] is None else fmt_ago_seconds(s["s_since_message"])
        return (
            "error",
            f"Collection has stopped: the last message from LTD's feed was received {when}. "
            "Live information on this site is out of date until it restarts.",
        )
    service_running = (
        s["scheduled_stop_events_now"] > 0
        if s["scheduled_stop_events_now"] is not None
        else 6 <= now_local().hour < 22
    )
    if s["entities_in_latest"] == 0 and service_running:
        since = (
            f"since {fmt_time(s['last_nonempty_at'])}"
            if s["last_nonempty_at"] is not None
            else "for more than 2 days"
        )
        return (
            "warning",
            f"LTD's real-time feed is empty: its servers are answering, but no bus positions or "
            f"predictions have come through {since}, while buses are scheduled to be running. "
            "Live views fill in again on their own when LTD's feed returns.",
        )
    return None


def is_mobile() -> bool:
    try:
        ua = st.context.headers.get("User-Agent", "") or ""
    except Exception:  # noqa: BLE001 — no browser (tests, scripts)
        return False
    return "Mobi" in ua or "Android" in ua


# User agents of crawlers, link previewers and monitoring tools that run the site's scripts.
BOT_AGENTS = re.compile(
    r"bot|crawl|spider|slurp|headless|lighthouse|preview|monitor|python|curl|wget", re.I
)


# A browser that has opened the site once with ?dont_count_me (the site's owner, on each of
# his browsers) carries this cookie and is left out of the visitor counts (the site's own and
# Google Analytics'), as WordPress stats leave out a logged-in owner. Set only on request.
NOT_COUNTED_COOKIE = analytics.NOT_COUNTED_COOKIE  # Google Analytics leaves it out too


def not_counted() -> bool:
    """Is this browser left out of the visitor counts? Opening any page with ?dont_count_me
    sets that (for 10 years) and says so."""
    if "dont_count_me" in st.query_params:
        st.html(
            f"<script>document.cookie = '{NOT_COUNTED_COOKIE}=1; max-age=315360000; path=/; "
            "SameSite=Lax';</script>",
            unsafe_allow_javascript=True,
        )
        st.toast("This browser won't be counted in the visitor numbers.")
        del st.query_params["dont_count_me"]
        return True
    try:
        return st.context.cookies.get(NOT_COUNTED_COOKIE) == "1"
    except Exception:  # noqa: BLE001 — no browser (tests, scripts)
        return False


def log_page_view(page: str, run: PageRun | None = None) -> None:
    """Count a page view in site.page_view: the time, the page (with the stop or route
    chosen on it), phone or computer, a random id for this browser tab's session (visits), and
    a visitor code that stays the same for this browser all day (visitors per day, as WordPress
    stats count them): the browser's internet address and type mixed with a random value that
    changes daily (site.visitor_salt) and is deleted the next day. The address itself is never
    stored. With it, how long the page took to draw on the server: `run`, timed to when the
    last of the page's sections finished. Logged once per page and choice, not on every rerun;
    never interrupts the page. Not at all for a browser that asked not to be counted
    (not_counted())."""
    if run is not None:
        run.script_done()
    if not_counted():
        return
    try:
        headers = st.context.headers
        ua = headers.get("User-Agent", "") or ""
        # Caddy, in front of the app, passes on the browser's address
        ip = (headers.get("X-Forwarded-For", "") or "").split(",")[0].strip()
        ip = ip or str(getattr(st.context, "ip_address", "") or "")
    except Exception:  # noqa: BLE001 — no browser (tests, scripts)
        return
    if not ua or not DATABASE_URL:
        return
    detail = st.query_params.get("stop") or st.query_params.get("route")
    if st.session_state.get("_page_view_logged") == (page, detail):
        return
    st.session_state["_page_view_logged"] = (page, detail)
    session_id = st.session_state.setdefault("_visit_id", uuid.uuid4().hex)
    device = (
        "bot"
        if BOT_AGENTS.search(ua)
        else ("phone" if "Mobi" in ua or "Android" in ua else "computer")
    )
    today = f"(now() at time zone '{LOCAL_TZ}')::date"

    def insert() -> None:
        load_ms = None
        if run is not None:
            run.finished.wait(timeout=60)
            load_ms = run.milliseconds()
        try:
            with psycopg.connect(DATABASE_URL, connect_timeout=3) as conn:
                # the site's login is read-only by default; these tables take writes
                conn.read_only = False
                conn.execute(f"delete from site.visitor_salt where day < {today}")
                conn.execute(
                    f"""
                    with salt as (
                        insert into site.visitor_salt (day) values ({today})
                        on conflict (day) do update set day = excluded.day
                        returning salt
                    )
                    insert into site.page_view
                        (session_id, page, detail, device, load_ms, visitor)
                    select %s, %s, %s, %s, %s, left(md5(salt.salt || %s), 16) from salt
                    """,
                    (session_id, page, detail, device, load_ms, f"{ip}|{ua}"),
                )
        except Exception:  # noqa: BLE001 — a missing table or a busy database is ignored
            pass

    # in the background: the visitor's page doesn't wait for the count (which itself waits for
    # the page's sections, to time them)
    threading.Thread(target=insert, daemon=True).start()


def fit_phone(fig):
    """On a phone, give the plot the screen's width: the legend above it, and the labels along
    the bottom level and fewer (every few hours, a handful of dates), as Plotly would otherwise
    tilt crowded labels. A chart that sets its own label angle (the stops along a route) keeps
    it."""
    if not is_mobile():
        return fig
    # a smaller legend, so its entries fit side by side on the narrow screen
    fig.update_layout(
        legend={
            "orientation": "h",
            "yanchor": "bottom",
            "y": 1.02,
            "x": 0,
            "xanchor": "left",
            "font": {"size": 13},
            "itemwidth": 30,
        }
    )
    xa = fig.layout.xaxis
    if xa.tickangle is not None:
        return fig
    fig.update_xaxes(tickangle=0)
    if xa.type == "date":
        fig.update_xaxes(nticks=4)
    elif xa.type == "category" or any(
        isinstance(v, str) for t in fig.data for v in (list(t.x) if t.x is not None else [])[:1]
    ):
        n = (
            len(xa.categoryarray)
            if xa.categoryarray is not None
            else len({v for t in fig.data if t.x is not None for v in t.x})
        )
        if n > 6:
            fig.update_xaxes(dtick=math.ceil(n / 5))
    return fig


def fmt_ago_seconds(s: float) -> str:
    if s < 90:
        return f"{s:.0f} s ago"
    if s < 5400:
        return f"{s / 60:.0f} min ago"
    return f"{s / 3600:.1f} h ago"


def empty_message(default: str) -> str:
    """A page's 'nothing to show' text; points at the notice when the feed itself is down."""
    try:
        if explain_feed():
            return "Nothing to show right now: see the notice at the top of the page."
    except Exception:  # noqa: BLE001
        pass
    return default


def feed_banner() -> None:
    """Show a site-wide notice when LTD's live feed is down or our collection has stopped."""
    try:
        problem = explain_feed()
    except Exception:  # noqa: BLE001 — a status notice must never break a page
        return
    if problem:
        level, msg = problem
        (st.error if level == "error" else st.warning)(msg)


def require_marts() -> None:
    """Pages that need reliability numbers stop here until the analysis layer exists."""
    if not marts_ready():
        st.info(
            "Reliability numbers appear once the analysis has run on a few hours of collected "
            "bus positions. It refreshes every 15 minutes."
        )
        st.stop()


def schedule_join(pred_alias: str = "p") -> tuple[str, str]:
    """SQL fragments to attach the interpolated scheduled time to a prediction row.

    Returns (join_clause, scheduled_expr). Uses the analysis layer when it exists;
    otherwise falls back to the feed's own scheduled_time (coarser: repeats the
    previous timepoint at non-timepoints).
    """
    if marts_ready():
        return (
            f"left join intermediate.int_scheduled_stop_events se on se.trip_id = {pred_alias}.trip_id "
            f"and se.service_date = {pred_alias}.start_date and se.stop_sequence = {pred_alias}.stop_sequence",
            f"coalesce(se.scheduled_arrival, {pred_alias}.scheduled_time)",
        )
    return "", f"{pred_alias}.scheduled_time"


NEXT_STOP_CLEARANCE_M = 25  # a stop the bus is within this far of counts as reached


def next_stops(buses: pd.DataFrame, marker: int | None = None) -> pd.DataFrame:
    """Where each bus is going next, from where it actually is: its GPS position is placed on
    its trip's route shape, and the next two stops are the first two scheduled stops ahead of
    it along the shape (a stop within NEXT_STOP_CLEARANCE_M counts as reached). LTD's own
    "next stop" can be a stop the bus has just passed (LTD keeps a time for stops already
    served), so it is used only as a hint for which pass of a street the bus is on: the bus is
    placed between two stops before and two stops after LTD's next stop.

    buses: vehicle_id, trip_id, start_date, lat, lon, next_seq (LTD's hint, may be missing).
    Returns one row per bus that could be placed: vehicle_id, bus_frac, ltd_seq, and for the
    next stop and the one after (suffixes 1 and 2): seq, stop_id, stop name, lat, lon, time
    (LTD's predicted arrival, else the timetable's), time_src ('LTD' or 'timetable'), and the
    route's path from the bus to stop 1 and from stop 1 to stop 2 (GeoJSON, WGS84)."""
    rows = buses.dropna(subset=["trip_id", "lat", "lon"])
    if rows.empty or not marts_ready():
        return pd.DataFrame()
    fv = current_fv()
    sql = f"""
        with v as (
            select * from unnest(%s::text[], %s::text[], %s::date[], %s::float8[], %s::float8[],
                                 %s::int[])
                as v(vehicle_id, trip_id, start_date, lon, lat, hint_seq)
        ),
        s as (  -- the trip's stops in order, with where each lies along the shape
            select f.trip_id, f.stop_sequence, f.stop_id, f.frac,
                   row_number() over (partition by f.trip_id order by f.stop_sequence) as k
            from intermediate.int_stop_shape_fractions f
            where f.feed_version_id = {fv} and f.is_usable
              and f.trip_id in (select trip_id from v)
        ),
        g as (
            select v.*, l.line_m, l.length_m,
                   ST_Transform(ST_SetSRID(ST_MakePoint(v.lon, v.lat), 4326), 32610) as pt,
                   (select k from s where s.trip_id = v.trip_id
                      and s.stop_sequence >= v.hint_seq order by s.stop_sequence limit 1) as hint_k
            from v
            join gtfs.trips t on t.trip_id = v.trip_id and t.feed_version_id = {fv}
            join intermediate.int_shape_lines l
              on l.shape_id = t.shape_id and l.feed_version_id = t.feed_version_id
        ),
        w as materialized (  -- the stretch of shape to look in: two stops either side of LTD's next stop
            select g.*,
                   coalesce((select s.frac from s where s.trip_id = g.trip_id
                               and s.k = g.hint_k - 2), 0) as lo,
                   coalesce((select s.frac from s where s.trip_id = g.trip_id
                               and s.k = g.hint_k + 2), 1) as hi
            from g
        ),
        placed as materialized (
            select w.*,
                   lo + ST_LineLocatePoint(ST_LineSubstring(line_m, lo, greatest(hi, lo + 1e-6)), pt)
                        * (greatest(hi, lo + 1e-6) - lo) as bus_frac
            from w
        ),
        ahead as (
            select p.vehicle_id, p.trip_id, p.start_date, p.line_m, p.bus_frac, p.hint_seq,
                   s.stop_sequence, s.stop_id, s.frac,
                   row_number() over (partition by p.vehicle_id order by s.stop_sequence) as n
            from placed p
            join s on s.trip_id = p.trip_id
                  and s.frac > p.bus_frac + {NEXT_STOP_CLEARANCE_M} / nullif(p.length_m, 0)
        ),
        two as materialized (
            select a.*, st.stop_name, st.stop_lat, st.stop_lon,
                   coalesce(pc.arrival_time, pc.departure_time) as predicted,
                   coalesce(se.scheduled_arrival, pc.scheduled_time) as scheduled
            from ahead a
            join gtfs.stops st on st.stop_id = a.stop_id and st.feed_version_id = {fv}
            left join rt.prediction_current pc
              on pc.trip_id = a.trip_id and pc.start_date = a.start_date
             and pc.stop_sequence = a.stop_sequence
            left join intermediate.int_scheduled_stop_events se
              on se.trip_id = a.trip_id and se.service_date = a.start_date
             and se.stop_sequence = a.stop_sequence
            where a.n <= 2
        )
        select a.vehicle_id, a.bus_frac, a.hint_seq as ltd_seq,
               a.stop_sequence as seq1, a.stop_id as stop_id1, a.stop_name as name1,
               a.stop_lat as lat1, a.stop_lon as lon1,
               coalesce(a.predicted, a.scheduled) as time1,
               case when a.predicted is not null then 'LTD' else 'timetable' end as src1,
               b.stop_sequence as seq2, b.stop_id as stop_id2, b.stop_name as name2,
               b.stop_lat as lat2, b.stop_lon as lon2,
               coalesce(b.predicted, b.scheduled) as time2,
               case when b.predicted is not null then 'LTD' else 'timetable' end as src2,
               ST_AsGeoJSON(ST_Transform(ST_LineSubstring(a.line_m, a.bus_frac, a.frac), 4326))
                   as path1,
               case when b.frac is not null then ST_AsGeoJSON(ST_Transform(
                   ST_LineSubstring(a.line_m, a.frac, b.frac), 4326)) end as path2
        from two a
        left join two b on b.vehicle_id = a.vehicle_id and b.n = 2
        where a.n = 1
    """
    params = (
        rows["vehicle_id"].astype(str).tolist(),
        rows["trip_id"].astype(str).tolist(),
        [None if pd.isna(d) else pd.Timestamp(d).date() for d in rows["start_date"]],
        rows["lon"].astype(float).tolist(),
        rows["lat"].astype(float).tolist(),
        [int(x) if pd.notna(x) else None for x in rows["next_seq"]],
    )
    try:
        return q_fresh(sql, params, marker=marker)
    except Exception:  # noqa: BLE001 — the analysis tables may be rebuilding
        return pd.DataFrame()


def live_buses(route_id: str | None = None, direction: int | None = None) -> pd.DataFrame:
    """Every bus that reported in the last 10 minutes (or those on one route, optionally in one
    direction): where it is, its trip, LTD's next stop and the one after with their predicted
    times, and how late LTD's prediction puts it (delay_s). The Live map and a route's report
    card."""
    FV = str(current_fv())
    where = ""
    params: tuple = ()
    if route_id is not None:
        where = "where t.route_id = %s" + (
            " and t.direction_id = %s" if direction is not None else ""
        )
        params = (str(route_id), *(() if direction is None else (int(direction),)))
    sj, sched = schedule_join("p")
    return q_fresh(
        f"""
        with latest as (
            select distinct on (vehicle_id) *
            from rt.vehicle_position
            where position_timestamp between now() - interval '10 minutes' and now() + interval '5 minutes'
            order by vehicle_id, position_timestamp desc
        )
        select vp.vehicle_id, vp.trip_id, vp.start_date, vp.route_id, r.route_short_name as route,
               t.trip_headsign as headsign,
               vp.latitude as lat, vp.longitude as lon, vp.bearing, vp.speed_mps, vp.occupancy_status,
               vp.position_timestamp,
               p.stop_sequence as next_seq, p2.stop_sequence as seq2,
               s.stop_name as next_stop, s.stop_lat as next_lat, s.stop_lon as next_lon,
               coalesce(p.arrival_time, p.departure_time) as next_time,
               s2.stop_name as stop2, s2.stop_lat as lat2s, s2.stop_lon as lon2s,
               coalesce(p2.arrival_time, p2.departure_time) as time2,
               coalesce(p.arrival_delay, p.departure_delay,
                        extract(epoch from coalesce(p.arrival_time, p.departure_time) - {sched})::int) as delay_s
        from latest vp
        left join gtfs.trips t  on t.trip_id = vp.trip_id and t.feed_version_id = {FV}
        left join gtfs.routes r on r.route_id = t.route_id and r.feed_version_id = t.feed_version_id
        left join lateral (
            select * from rt.prediction_current x
            where x.trip_id = vp.trip_id and x.start_date = vp.start_date
              and coalesce(x.arrival_time, x.departure_time) >= vp.position_timestamp - interval '30 seconds'
            order by x.stop_sequence limit 1
        ) p on true
        left join gtfs.stops s  on s.stop_id = p.stop_id and s.feed_version_id = t.feed_version_id
        left join lateral (
            select * from rt.prediction_current x
            where x.trip_id = vp.trip_id and x.start_date = vp.start_date and x.stop_sequence > p.stop_sequence
            order by x.stop_sequence limit 1
        ) p2 on true
        left join gtfs.stops s2 on s2.stop_id = p2.stop_id and s2.feed_version_id = t.feed_version_id
        {sj}
        {where}
        order by vp.vehicle_id
    """,
        params,
        marker=live_marker()["fid"],
    )


def arrow_safe(df: pd.DataFrame) -> pd.DataFrame:
    """Streamlit sends tables to the browser via Arrow, which needs one type per column.
    Raw tables can hold mixed values (e.g. jsonb, ints next to strings); stringify those.
    Columns holding a single type (all text, or all clock times) are left alone."""
    out = df.copy()
    for c in out.columns:
        if out[c].dtype == object:
            kinds = {type(v) for v in out[c] if v is not None and not pd.isna(v)}
            if len(kinds) <= 1 and kinds <= {str, dtime, date}:
                continue
            out[c] = out[c].map(lambda v: None if v is None else str(v))
    return out


def table(df: pd.DataFrame, **kwargs) -> None:
    """st.dataframe with mixed-type columns made safe for the browser transfer."""
    st.dataframe(arrow_safe(df), **kwargs)


# ------------------------------------------------------------ table columns ----
def local_times(s: pd.Series) -> pd.Series:
    """Timestamps as timezone-aware Eugene times, for time columns."""
    return pd.to_datetime(s, utc=True).dt.tz_convert(LOCAL_TZ)


def late_minutes(seconds: pd.Series) -> pd.Series:
    """Seconds behind schedule -> minutes (negative = early)."""
    return pd.to_numeric(seconds, errors="coerce") / 60


def col_time(label: str, help: str | None = None):
    return st.column_config.DatetimeColumn(label, format="h:mm a", timezone=LOCAL_TZ, help=help)


def col_ago(label: str = "Ago"):
    return st.column_config.DatetimeColumn(label, format="distance", timezone=LOCAL_TZ)


def col_date(label: str, help: str | None = None):
    return st.column_config.DateColumn(label, format="MMM D, YYYY", help=help)


def col_late(label: str = "Min late (vs timetable)", help: str | None = None):
    return st.column_config.NumberColumn(
        label,
        format="%.1f",
        help=help or "Minutes behind the printed timetable; negative = early.",
    )


def col_minutes(label: str, fmt: str = "%.0f min", help: str | None = None):
    return st.column_config.NumberColumn(label, format=fmt, help=help)


def col_count(label: str, help: str | None = None):
    return st.column_config.NumberColumn(label, format="localized", help=help)


@st.cache_data(ttl=6 * 3600, show_spinner=False)
def collection_start() -> date | None:
    """The first day of collection (the day of the first message stored)."""
    df = _run(
        "select (fetched_at at time zone %s)::date as d from rt.fetch order by fetch_id limit 1",
        (LOCAL_TZ,),
    )
    return None if df.empty else df["d"][0]


# -------------------------------------------------------------- formatting ----


def fmt_dt(ts) -> str:
    """'Sep 18, 2:25 pm'. Accepts tz-aware or naive-local timestamps; blank for missing."""
    if ts is None or (isinstance(ts, float) and math.isnan(ts)) or pd.isna(ts):
        return ""
    ts = pd.Timestamp(ts)
    if ts.tzinfo is not None:
        ts = ts.tz_convert(LOCAL_TZ)
    return ts.strftime("%b %-d, %-I:%M %p").replace("AM", "am").replace("PM", "pm")


def fmt_time(ts) -> str:
    """'2:25 pm'."""
    if ts is None or pd.isna(ts):
        return ""
    ts = pd.Timestamp(ts)
    if ts.tzinfo is not None:
        ts = ts.tz_convert(LOCAL_TZ)
    return ts.strftime("%-I:%M %p").replace("AM", "am").replace("PM", "pm")


def fmt_date(d) -> str:
    """'Sep 18' or 'Sep 18, 2026' if not this year."""
    if d is None or pd.isna(d):
        return ""
    d = pd.Timestamp(d)
    return d.strftime("%b %-d") if d.year == local_today().year else d.strftime("%b %-d, %Y")


def fmt_ago(ts, now=None) -> str:
    """'3 min ago'. Live views pass now=data_now() so the text changes only with new data."""
    if ts is None or pd.isna(ts):
        return "never"
    ts = pd.Timestamp(ts)
    if now is None:
        now = pd.Timestamp.now(tz=ts.tzinfo) if ts.tzinfo else pd.Timestamp.now()
    else:
        now = pd.Timestamp(now)
    s = int((now - ts).total_seconds())
    if s < 60:
        return "just now"
    if s < 3600:
        return f"{s // 60} min ago"
    if s < 86400:
        return f"{s // 3600} h ago"
    return f"{s // 86400} d ago"


def fmt_delay(seconds) -> str:
    """'0.3 min late', '2.0 min early', '12 min late': tenths of a minute under 10 minutes,
    whole minutes above; 'on time' only when it rounds to 0.0."""
    if seconds is None or pd.isna(seconds):
        return "—"
    s = float(seconds)
    m = abs(s) / 60
    if round(m, 1) == 0:
        return "on time"
    txt = f"{m:.1f}" if m < 9.95 else f"{m:.0f}"
    return f"{txt} min {'late' if s > 0 else 'early'}"


def fmt_pct(num, den) -> str:
    if not den:
        return "—"
    return f"{100 * num / den:.0f}%"


def hour_label(h: int) -> str:
    """0 -> '12 am', 13 -> '1 pm'."""
    h = int(h) % 24
    suffix = "am" if h < 12 else "pm"
    return f"{h % 12 or 12} {suffix}"


def status_from_delay(delay_s) -> str:
    if delay_s is None or pd.isna(delay_s):
        return "unknown"
    d = float(delay_s)
    if d < -60:
        return "early"
    if d > 600:
        return "very_late"
    if d > 300:
        return "late"
    return "on_time"


def weekday_type_label(w: str) -> str:
    return {"weekday": "Weekdays", "saturday": "Saturdays", "sunday": "Sundays"}.get(w, w)


# ----------------------------------------------------------------- filters ----


WEEKDAYS = ["Mon", "Tue", "Wed", "Thu", "Fri"]


PERIODS = {"7d": "Last 7 days", "30d": "Last 30 days", "all": "All data"}
DAY_CHOICES = {
    "all": "All days",
    "weekday": "Weekdays",
    "saturday": "Saturdays",
    "sunday": "Sundays",
}


def _remembered(key: str, param: str, options: list[str], default: str) -> None:
    """Start a filter widget at the visitor's last choice on any page (kept in the session), or
    at the page address's choice (?period=30d, from a link or a bookmark), else the default."""
    if st.session_state.get(key) in options:
        # Re-assigned on purpose: when the visitor moves to another page, Streamlit drops a
        # widget's state at the end of that page's first run, so the buttons were drawn with
        # nothing selected (while the numbers used the default). Setting it here makes the
        # value the new page's own, so its button shows as chosen.
        st.session_state[key] = st.session_state[key]
        return
    for v in (st.session_state.get(f"_{key}"), st.query_params.get(param)):
        if v in options:
            st.session_state[key] = v
            return
    st.session_state[key] = default


def _keep_one(key: str) -> None:
    """A segmented control clicked on its selected option clears it; keep the last choice."""
    if st.session_state.get(key) is None:
        st.session_state[key] = st.session_state.get(f"_{key}")


DEFAULT_PERIOD = "30d"  # long enough that one odd day doesn't dominate, recent enough to
# follow timetable changes


def address_param(param: str, value: str | None) -> None:
    """Keep ?param=value in the page's address (None or '': take it out), so the page can be
    bookmarked and shared as it stands. Written only when it changes: each write makes
    Streamlit, in the browser, hold on to the parameters as written and send those, not the
    new address's own, when a link of the site is followed in place (static/site.js). Written
    on every run, a page with any choice made on it sent every link from it to the wrong
    route or stop."""
    if value:
        if st.query_params.get(param) != value:
            st.query_params[param] = value
    elif param in st.query_params:
        del st.query_params[param]


def page_filters() -> tuple[date, str | None]:
    """The period and days the page's numbers cover: (start_date, day filter), where the day
    filter is None, 'weekday', 'saturday', 'sunday', or 'dow:N' for one weekday (1 = Monday).
    Turn them into SQL with since_sql() and day_sql().

    Draws nothing: the choice is read from the filter buttons' state, so a page can read it
    first and draw the buttons (filter_buttons) wherever they belong, after the cards that
    follow them if need be. The choice follows the visitor from page to page and is kept in the
    page's address, so a shared or bookmarked link opens with it."""
    _remembered("f_period", "period", list(PERIODS), DEFAULT_PERIOD)
    period = st.session_state.get("f_period") or DEFAULT_PERIOD
    # "last 7 days" is today and the 6 days before it, as in marts.mart_lateness
    start = (
        {
            "7d": local_today() - timedelta(days=6),
            "30d": local_today() - timedelta(days=29),
        }.get(period)
        or collection_start()
        or date(2000, 1, 1)
    )
    _remembered("f_days", "days", list(DAY_CHOICES), "all")
    day = st.session_state.get("f_days") or "all"
    wt = None if day == "all" else day
    one = None
    if wt == "weekday":
        _remembered("f_dow", "weekday", ["all", *WEEKDAYS], "all")
        one = st.session_state.get("f_dow")
        if one in WEEKDAYS:
            wt = f"dow:{WEEKDAYS.index(one) + 1}"
    # remember the choice for the next page, and show it in the address
    st.session_state["_f_period"], st.session_state["_f_days"] = period, day
    st.session_state["_f_dow"] = one or "all"
    st.session_state["_f_wt"] = wt  # for the titles (days_suffix)
    st.session_state["_f_start"] = start  # for charts drawn without it (the trend)
    for param, value, default in (
        ("period", period, DEFAULT_PERIOD),
        ("days", day, "all"),
        ("weekday", one if wt and wt.startswith("dow:") else None, None),
    ):
        address_param(param, value if value != default else None)
    return start, wt


def filter_buttons() -> None:
    """The period and days buttons everything on the page follows (page_filters() reads
    them), in a compact row."""
    c1, c2 = st.columns([1, 1])
    c1.segmented_control(
        "Period",
        list(PERIODS),
        format_func=PERIODS.get,
        key="f_period",
        on_change=_keep_one,
        args=("f_period",),
    )
    c2.segmented_control(
        "Days",
        list(DAY_CHOICES),
        format_func=DAY_CHOICES.get,
        key="f_days",
        on_change=_keep_one,
        args=("f_days",),
    )
    if st.session_state.get("_f_days") == "weekday":
        c2.segmented_control(
            "Which weekday",
            ["all", *WEEKDAYS],
            format_func=lambda d: "All weekdays" if d == "all" else d,
            key="f_dow",
            on_change=_keep_one,
            args=("f_dow",),
        )


def days_suffix() -> str:
    """The days the page's numbers cover, for a title: ', Saturdays', ', weekdays',
    ', Mondays'; nothing for all days (the default). Every title whose chart or table follows
    the days filter ends with it, so what is shown is always said where it is shown."""
    wt = st.session_state.get("_f_wt")
    if not wt:
        return ""
    return f", {day_label(wt)}"


def current_days() -> str | None:
    """The page's days filter (as page_filters() returned it), for charts drawn without it."""
    return st.session_state.get("_f_wt")


def current_start() -> date | None:
    """The first day of the page's period (as page_filters() returned it)."""
    return st.session_state.get("_f_start")


def _mirror(name: str) -> None:
    """A click on the repeated filter buttons (filters_again) sets the page's own."""
    v = st.session_state.get(f"f2_{name}")
    if v is not None:
        st.session_state[f"f_{name}"] = v


def filters_again() -> None:
    """The page's period and days buttons again, further down a long page: they show what
    everything below follows, and change it from here (the same choice as at the top)."""
    with st.container(key="filters_again"):  # styled in static/site.css
        c1, c2 = st.columns([1, 1])
        for name in ("period", "days", "dow"):
            st.session_state[f"f2_{name}"] = st.session_state.get(f"_f_{name}")
        c1.segmented_control(
            "Period",
            list(PERIODS),
            format_func=PERIODS.get,
            key="f2_period",
            on_change=_mirror,
            args=("period",),
        )
        c2.segmented_control(
            "Days",
            list(DAY_CHOICES),
            format_func=DAY_CHOICES.get,
            key="f2_days",
            on_change=_mirror,
            args=("days",),
        )
        if st.session_state.get("_f_days") == "weekday":
            c2.segmented_control(
                "Which weekday",
                ["all", *WEEKDAYS],
                format_func=lambda d: "All weekdays" if d == "all" else d,
                key="f2_dow",
                on_change=_mirror,
                args=("dow",),
            )


def filter_query() -> str:
    """The current period/days choice as a query string ('period=30d&days=weekday'), for links
    that open another page with the same filters. Empty when everything is at its default."""
    parts = []
    period = st.session_state.get("_f_period", "30d")
    day = st.session_state.get("_f_days", "all")
    one = st.session_state.get("_f_dow", "all")
    if period != "30d":
        parts.append(f"period={period}")
    if day != "all":
        parts.append(f"days={day}")
        if day == "weekday" and one in WEEKDAYS:
            parts.append(f"weekday={one}")
    return "&".join(parts)


LOCAL_TODAY_SQL = f"(now() at time zone '{LOCAL_TZ}')::date"
# today's service date: trips after midnight count to the day before until 3 am
SERVICE_TODAY_SQL = f"((now() at time zone '{LOCAL_TZ}') - interval '3 hours')::date"


def since_sql(start: date, col: str = "service_date") -> str:
    """SQL condition for "col is within the page's period". The rolling periods are written
    from their name (today minus 29 days, worked out by the database) rather than as today's
    date, so the query is the same tomorrow: its kept result is then brought up to date in the
    background (q) instead of every page starting cold each morning. All data: from `start`."""
    days = {"7d": 6, "30d": 29}.get(period_key(start))
    if days is not None:
        return f"{col} >= {LOCAL_TODAY_SQL} - {days}"
    return f"{col} >= date '{start:%Y-%m-%d}'"


def day_sql(
    wt: str | None, date_col: str = "service_date", type_col: str = "weekday_type"
) -> tuple[str, tuple]:
    """SQL fragment ('and ...') and parameters for a page_filters() day filter."""
    if not wt:
        return "", ()
    if wt.startswith("dow:"):
        return f"and extract(isodow from {date_col}) = %s", (int(wt[4:]),)
    return f"and {type_col} = %s", (wt,)


def day_label(wt: str | None) -> str:
    if not wt:
        return "all days"
    if wt.startswith("dow:"):
        return ["Mondays", "Tuesdays", "Wednesdays", "Thursdays", "Fridays"][int(wt[4:]) - 1]
    # 'weekdays'; day names keep their capital ('Saturdays')
    return "weekdays" if wt == "weekday" else weekday_type_label(wt)


HEADSIGN_WORDS = {
    "SPFLD": "Springfield",
    "STA": "Station",
    "EUG": "Eugene",
    "MKTPL": "Marketplace",
    "CTR": "Center",
    "BR": "Bridge",
    "RD": "Rd",
    "TO": "to",
    "VIA": "via",
    "AND": "and",
    "AT": "at",
}
HEADSIGN_KEEP = {"UO", "LCC", "VRC", "EmX", "EMX"}


def _headsign_word(w: str) -> str:
    if "/" in w:  # "LOWELL/LCC", "DOWNTOWN LOOP/ CAMPBELL"
        return "/".join(_headsign_word(part) for part in w.split("/"))
    key = w.upper()
    if key in HEADSIGN_WORDS:
        return HEADSIGN_WORDS[key]
    if w in HEADSIGN_KEEP or key == "EMX":
        return "EmX" if key == "EMX" else w
    if w.isupper() or (w[:1].isdigit() and w[1:].isupper()):  # "THURSTON", "5TH", "11TH"
        return w.capitalize() if w[:1].isalpha() else w.lower()
    return w


def clean_headsign(headsign, route_short=None) -> str:
    if headsign is None or (isinstance(headsign, float) and math.isnan(headsign)):
        return ""
    # "<>" joins the two halves of the sign; kept as "→" unless a "to"/"via" already joins them
    text = str(headsign).replace("< >", " → ").replace("<>", " → ").replace("/ ", "/")
    words = [w for w in text.split() if w not in ("<", ">")]
    route = None if route_short is None or pd.isna(route_short) else str(route_short).lower()

    def same_route(w: str) -> bool:
        w = w.lower()
        return w == route or (w.isdigit() and route.isdigit() and int(w) == int(route))

    if route:
        words = [w for w in words if not same_route(w)]
        # "103 EmX WEST 11TH ...": a leading internal number on a route whose name isn't a number
        if words and words[0].isdigit() and not route.isdigit():
            words = words[1:]
    words = [_headsign_word(w) for w in words]
    # drop connecting words left dangling by the removals ("to to", leading or trailing "to")
    out: list[str] = []
    for w in words:
        if w in ("to", "via", "→") and out and out[-1] in ("to", "via", "→"):
            if out[-1] == "→":  # "→ to" / "→ via": the word says it better
                out[-1] = w
            continue
        out.append(w)
    while out and out[0] in ("to", "via", "→", "-"):
        out.pop(0)
    while out and out[-1] in ("to", "via", "→", "-"):
        out.pop()
    # a sign that says only the route's own name: show it as it is rather than nothing
    return " ".join(out) or " ".join(_headsign_word(w) for w in text.split() if w not in "<>")


def clean_headsigns(
    df: pd.DataFrame, headsign: str = "headsign", route: str = "route"
) -> pd.Series:
    return pd.Series(
        [clean_headsign(h, r) for h, r in zip(df[headsign], df[route], strict=False)],
        index=df.index,
    )


# ------------------------------------------------ precomputed lateness (mart_lateness) ----


def period_key(start: date) -> str:
    """page_filters()' period as mart_lateness names it."""
    today = local_today()
    if start == today - timedelta(days=6):
        return "7d"
    if start == today - timedelta(days=29):
        return "30d"
    return "all"


def days_key(wt: str | None) -> str:
    """page_filters()' day filter as mart_lateness names it: all, weekday, saturday, sunday, dowN."""
    if not wt:
        return "all"
    return "dow" + wt[4:] if wt.startswith("dow:") else wt


def lateness(start: date, wt: str | None, level: str) -> pd.DataFrame:
    """Rows of marts.mart_lateness for a page's filters at one level: overall, hour, route,
    route_hour or stop. Every scored arrival at every stop, against the timetable. Empty while
    the table is being created (the first analysis build after an update)."""
    if not q("select to_regclass('marts.mart_lateness') is not null as ok")["ok"][0]:
        return pd.DataFrame()
    # Everything but the per-stop rows comes in one result (a few hundred rows: all routes
    # together and each route, overall and by hour), and the level asked for is picked out
    # here: once a page has been drawn, choosing a route asks the database nothing.
    df = q(
        f"select * from marts.mart_lateness where period = %s and days = %s "
        f"and stop_id is {'not null' if level == 'stop' else 'null'} "
        "order by route_id, stop_id, hour_local",
        (period_key(start), days_key(wt)),
    )
    if level != "stop":
        by_route, by_hour = df["route_id"].notna(), df["hour_local"].notna()
        df = df[
            (by_route if level in ("route", "route_hour") else ~by_route)
            & (by_hour if level in ("hour", "route_hour") else ~by_hour)
        ].reset_index(drop=True)
        if level in ("hour", "route_hour"):
            df["hour_local"] = df["hour_local"].astype(int)
    for c in ("median_delay_s", "p10_delay_s", "p90_delay_s"):
        df[c] = df[c].astype(float)
    return df


def recomputing_note() -> None:
    st.info(
        "The numbers are being recomputed after an update to the site. "
        "They'll be back within about 20 minutes."
    )


def route_rank(start: date, wt: str | None) -> pd.DataFrame:
    """Every route's record for a period (all its stops): the report-card table on Routes
    and the Overview. worst_hour / worst_delay_s: the hour of day when the typical bus on the
    route ran latest, and how late (hours with at least 10 arrivals)."""
    r = lateness(start, wt, "route")
    if r.empty:
        return r
    h = lateness(start, wt, "route_hour")
    h = h[h["n"] >= 10]
    worst = (
        h.sort_values(["route_id", "median_delay_s", "hour_local"], ascending=[True, False, True])
        .drop_duplicates("route_id")[["route_id", "hour_local", "median_delay_s"]]
        .rename(columns={"hour_local": "worst_hour", "median_delay_s": "worst_delay_s"})
    )
    return (
        r.merge(worst, on="route_id", how="left")
        .sort_values("median_delay_s")
        .reset_index(drop=True)
    )


def worst_hour_label(hour, delay_s) -> str:
    """'5 pm (4 min late)': when a route's typical bus runs latest."""
    if hour is None or pd.isna(hour):
        return "—"
    return f"{hour_label(int(hour))} ({fmt_delay(delay_s)})"


@section
def every_route_card(start: date, wt: str | None, period: str, key: str) -> None:
    """'Every route': each route's record for the page's period in one sortable table, every
    row opening the route's report card (the Overview and the Routes page)."""
    with card(key):
        st.subheader(
            f"Every route{days_suffix()}",
            help=f"{period[0].upper() + period[1:]}, every stop. Click a column heading to "
            "sort, again to reverse.",
        )
        with loading(key, 545):
            rank = route_rank(start, wt)
            if not rank.empty:
                route_table(rank, start, key=key)
            elif lateness(start, None, "overall").empty:
                recomputing_note()
            else:
                st.info("No scored arrivals in the selected period yet.")


def route_table(rank: pd.DataFrame, start: date, key: str) -> None:
    """Every route in one sortable, clickable table (rows from route_rank()), by route number:
    minutes off, the typical bus, the 8-in-10 range, the latest hour of the day, today so far."""
    routes = routes_by_service()
    long_names = dict(
        zip(routes["route_id"].astype(str), routes["route_long_name"].fillna(""), strict=False)
    )
    today_r = today_lateness(group_by_route=True)
    today_of = {
        str(r.route_id): (r.median_delay_s if r.n >= 10 else None) for r in today_r.itertuples()
    }
    lo, hi = range_scale(rank)
    rows = []
    for r in rank.itertuples():
        rid = str(r.route_id)
        today = today_of.get(rid)
        rows.append(
            {
                "href": route_link(r.route_id),
                "hover": f"Route {r.route_short_name}: {int(r.n):,} arrivals measured since "
                f"{fmt_date(start)}",
                "route": r.route_short_name,
                "name": long_names.get(rid, ""),
                **range_fields(
                    r.p10_delay_s, r.median_delay_s, r.p90_delay_s, lo, hi, r.mean_abs_delay_s
                ),
                "worst": worst_hour_label(r.worst_hour, r.worst_delay_s),
                # in the order of the service day: 5 am first, after midnight last
                "worst_s": None if pd.isna(r.worst_hour) else service_hour_key(r.worst_hour),
                "today": fmt_delay(today),
                "today_s": today,
            }
        )
    link_table(
        rows,
        [
            {"key": "route", "label": "Route", "width": "3.8em", "bold": True},
            {
                "key": "name",
                "label": "Name",
                "width": "minmax(6em, 1.2fr)",
            },
            *range_columns(lo, hi),
            {
                "key": "worst",
                "label": "Latest hour",
                "width": "10.8em",
                "num": True,
                "help": "The hour of day when the typical bus on this route runs latest, and how "
                "late it is then (hours with at least 10 arrivals). Sorts by time of day.",
                "sort": "worst_s",
                "first": "asc",
            },
            {
                "key": "today",
                "label": "Today so far",
                "width": "6.8em",
                "num": True,
                "help": "The typical bus today, as of the latest update (every 15 minutes).",
                "sort": "today_s",
                "first": "desc",
            },
        ],
        max_height=640,
        key=key,
        # by route number: the order riders know them in
        default_sort="route:asc",
    )


# ----------------------------------------------- how far off LTD's predictions are ----


def not_enough(start: date | None = None, wt: str | None = None, what: str = "arrivals") -> str:
    """The note shown where a chart or table hasn't enough data for the choices made, saying
    which wider choice may have enough."""
    tips = []
    if start is not None and period_key(start) != "all":
        tips.append(f"“{PERIODS['all']}”")
    if wt:
        tips.append(f"“{DAY_CHOICES['all']}”")
    return f"Not enough {what} yet for this choice." + (
        f" {' or '.join(tips)} may have enough." if tips else ""
    )


PREDICTION_OFF_NOTE = (
    "How much later or earlier than LTD's real-time prediction (what apps like Transit show) "
    "the bus came, by how many minutes away the prediction said the bus was: the line is the "
    "typical bus, the shading where 8 buses in 10 came, and 'on time' is when it was "
    "predicted. The thin grey line is the printed timetable's typical bus for the same bus "
    "arrivals (flat, because the timetable doesn't change as the bus gets nearer); hover for "
    "its 8 in 10. Minutes away is what the prediction said at the time, not when the bus "
    "actually came. Measured on bus arrivals that had a prediction 15 minutes out, each counted "
    "once at each distance; points with fewer than 20 are left out."
)

# the key for "every route together" in prediction_off() and countdown_off_chart()
ALL_ROUTES = ""


def prediction_off(start: date, wt: str | None) -> pd.DataFrame:
    """How far off the predictions were at each distance (basis 'sign', ahead_min 1-15) and the
    timetable (basis 'timetable'), all stops, every route together (route_id null) and each
    route, for the page's period and days (marts.mart_prediction_daily): n, the average
    minutes off, and the signed running counts the typical bus and the 8 in 10 are read from
    (eugene_bus_reliability/signed.py). Empty while the analysis is being rebuilt."""
    clause, params = day_sql(wt)
    try:
        return q(
            f"""
            select basis, ahead_min,
                   case when grouping(route_id) = 0 then route_id end as route_id,
                   sum(n) as n, sum(sum_abs_s)::float8 / nullif(sum(n), 0) as mean_abs_s,
                   {SIGNED_COUNT_SUMS}
            from marts.mart_prediction_daily
            where {since_sql(start)} {clause}
            group by grouping sets ((basis, ahead_min), (basis, ahead_min, route_id))
            """,
            params,
        )
    except Exception:  # noqa: BLE001 — the mart is being rebuilt
        return pd.DataFrame()


def countdown_off_chart(
    df: pd.DataFrame,
    names: dict[str, str],
    selected: list[str],
    all_label: str = "All routes",
    min_n: int = MIN_TYPICAL,
    colors: dict[str, str] | None = None,
) -> go.Figure | None:
    """How much later or earlier than predicted the bus came, against how many minutes away the
    prediction said it was, drawn as the lateness charts are: the typical bus (the line with
    dots) and the band 8 in 10 buses fell in; 'on time' (when it was predicted) is a plain grid
    line, not marked as on the lateness charts. A thin grey line: the printed timetable's typical bus for the same arrivals
    (flat, because the timetable doesn't change as the bus gets nearer); its 8 in 10 is in the
    hover text. One choice at a time (`selected`'s first key: ALL_ROUTES or a route id). A
    distance is drawn with min_n arrivals, its 8 in 10 with MIN_RANGE. None when it has fewer
    than two points."""
    if df.empty or not selected:
        return None
    key = selected[0]
    df = df.assign(
        _r=df["route_id"].astype(object).where(df["route_id"].notna(), ALL_ROUTES).astype(str)
    )
    g = df[
        (df["basis"] == "sign")
        & df["ahead_min"].between(1, 15)
        & (df["n"] >= min_n)
        & (df["_r"] == key)
    ].sort_values("ahead_min")
    if len(g) < 2:
        return None
    recs = g.to_dict("records")

    def mins(r, share):
        v = signed_percentile(r, share)
        return None if v is None else v / 60

    med = [mins(r, 0.5) for r in recs]
    lows = [mins(r, 0.1) for r in recs]
    highs = [mins(r, 0.9) for r in recs]
    if any(v is None for v in med + lows + highs):
        return None
    wide = [int(r["n"]) >= MIN_RANGE for r in recs]  # enough for the 8 in 10
    tt_rows = df[(df["basis"] == "timetable") & (df["_r"] == key) & (df["n"] >= min_n)]
    tt = tt_rows.to_dict("records")[0] if len(tt_rows) else None
    t_med = mins(tt, 0.5) if tt else None
    t_wide = bool(tt) and int(tt["n"]) >= MIN_RANGE
    t_lo = mins(tt, 0.1) if t_wide else None
    t_hi = mins(tt, 0.9) if t_wide else None
    has_tt = t_med is not None
    t_range = (
        f"8 in 10 buses: {fmt_range(t_lo * 60, t_hi * 60)}"
        if None not in (t_lo, t_hi)
        else f"8 in 10 buses: shown from {MIN_RANGE} arrivals"
    )
    label = all_label if key == ALL_ROUTES else names.get(key, key)
    colour = (colors or {}).get(key, BRAND)
    x = [int(m) for m in g["ahead_min"]]

    def words(v: float) -> str:
        return fmt_delay(v * 60).replace("late", "later").replace("early", "earlier")

    fig = go.Figure()
    if has_tt:
        # the timetable's typical bus for the same arrivals: a thin grey line across the chart
        fig.add_trace(
            go.Scatter(
                x=[0.5, 15.5],
                y=[t_med, t_med],
                mode="lines",
                name="Printed timetable",
                legendgroup="timetable",
                legendrank=3,
                line={"color": REF_GREY, "width": LINE_REF},
                hovertemplate=f"<b>Printed timetable ({in_parens(label)})</b><br>typical bus "
                f"{fmt_delay(t_med * 60)}<br>{t_range}"
                "<br>for the same bus arrivals<extra></extra>",
            )
        )
    band_runs(fig, x, lows, highs, wide, colour)
    fig.add_trace(
        go.Scatter(
            x=x,
            y=med,
            mode="lines+markers",
            name="Typical bus",
            legendrank=1,
            line={"color": colour, "width": LINE_MAIN},
            marker={"size": MARKER_MAIN},
            hovertext=[
                f"<b>{label}</b><br>predicted {m} min away: the typical bus came "
                + ("as predicted" if round(abs(v) * 60) < 6 else f"{words(v)} than predicted")
                + (
                    f"<br>8 in 10 buses: {fmt_range(lo * 60, hi * 60)} against the prediction"
                    if w
                    else f"<br>8 in 10 buses: shown from {MIN_RANGE} arrivals"
                )
                + f"<br>{float(r['mean_abs_s']) / 60:.1f} min off on average"
                + (
                    f"<br>printed timetable: typical bus {fmt_delay(t_med * 60)}"
                    + (f", 8 in 10 {fmt_range(t_lo * 60, t_hi * 60)}" if t_lo is not None else "")
                    if has_tt
                    else ""
                )
                + f"<br>{int(r['n']):,} bus arrivals"
                for m, v, lo, hi, r, w in zip(x, med, lows, highs, recs, wide, strict=False)
            ],
            hoverinfo="text",
        )
    )
    # "on time" (when it was predicted) is a plain grid line here, as on any other minute: with
    # the timetable's grey line on the chart too, a marked line at 0 read as a third series
    fig.update_layout(
        xaxis={
            "title": "Minutes away",
            "range": [0.5, 15.5],
            "tickvals": [1, 5, 10, 15],
            "zeroline": False,
        },
        yaxis=minutes_axis(
            med
            + [v for v, w in zip(lows + highs, wide + wide, strict=False) if w]
            + ([t_med] if has_tt else []),
            pad=0.3,
            bold_zero=False,
        ),
        legend={
            "orientation": "h",
            "yanchor": "bottom",
            "y": 1.02,
            "x": 0,
            "xanchor": "left",
            "traceorder": "normal",
        },
        hovermode="closest",
        height=440,
    )
    return fig


ON_TIME_LINE = "#4b5563"

# One look for every chart on the site: line weights, the grey of comparison lines, and (in
# show_chart) the text sizes and behaviour.
LINE_MAIN = 3.5  # the line a chart is about
MARKER_MAIN = 8
LINE_ROUTE = 2.5  # one of several lines of equal standing (a line per route)
LINE_REF = 2.5  # a comparison line (all routes together, the timetable)
MARKER_REF = 6
REF_GREY = "#9aa0a6"


CHART_TEXT = "#31333f"  # Streamlit's text colour, so charts read as part of the page
CHART_GRID = "#e4e8ea"


def show_chart(fig: go.Figure, left: int | None = None) -> None:
    """Draw a Plotly chart the way every chart on the site is drawn: the page's font at a
    readable size, light grid lines, the legend above the plot on a phone, no toolbar, and no
    zooming or panning by accident (dragging a finger over a chart on a phone should scroll the
    page); hovering still shows the numbers. Margins a chart sets itself are kept. left: a
    fixed left margin in pixels, the same for charts stacked one above the other so their
    plots start at the same place (otherwise it grows to fit the axis labels)."""
    margin = {
        side: default
        for side, default in (("l", 10), ("r", 10), ("t", 30), ("b", 10))
        if getattr(fig.layout.margin, side) is None
    }
    fig.update_layout(
        template="plotly_white",
        font={
            "family": '"Source Sans", "Source Sans Pro", sans-serif',
            "size": 15,
            "color": CHART_TEXT,
        },
        paper_bgcolor="rgba(0,0,0,0)",
        plot_bgcolor="rgba(0,0,0,0)",
        hoverlabel={"font": {"size": 15}},
        legend={"font": {"size": 15}},
        margin=margin,
        dragmode=False,
    )
    axis = {
        "tickfont": {"size": 14},
        "title_font": {"size": 15},
        "gridcolor": CHART_GRID,
        "automargin": True,
        "fixedrange": True,
    }
    fig.update_xaxes(**axis)
    if fig.layout.xaxis.showgrid is None:  # no vertical grid lines unless a chart asks for them
        fig.update_xaxes(showgrid=False)
    fig.update_yaxes(**axis)

    # An axis title of "" is not no title: Plotly still keeps room for it beside the tick
    # labels (about 25 px), which on a phone was a wide empty strip left of the minutes. Only
    # an absent title takes no room, so empty ones are removed.
    def _no_empty_title(ax) -> None:
        if ax.title.text is not None and not str(ax.title.text).strip():
            ax.title.text = None

    fig.for_each_xaxis(_no_empty_title)
    fig.for_each_yaxis(_no_empty_title)
    if left is not None:
        fig.update_layout(margin={"l": left})
        fig.update_yaxes(automargin=False, title_standoff=8)
    if fig.layout.legend.title.text is not None and not str(fig.layout.legend.title.text).strip():
        fig.layout.legend.title.text = None
    st.plotly_chart(
        fit_phone(fig),
        width="stretch",
        theme=None,
        config={"displayModeBar": False, "scrollZoom": False},
    )


def on_time_line(fig: go.Figure) -> None:
    """The 'on time' reference (0 minutes against the timetable) on a minutes axis: a dashed dark
    grey line drawn over the bands, as in the tables. The axis labels it (minutes_axis)."""
    fig.add_hline(y=0, line_width=1.6, line_dash="dash", line_color=ON_TIME_LINE, layer="above")


def minutes_axis(values, pad: float = 0.5, bold_zero: bool = True) -> dict:
    """A minutes-against-the-timetable axis fitted to the values (and 0), labelled in words:
    'on time' at 0, then '2 min late', '1 min early' (no signs to decode). 'on time' is in bold
    where the chart marks it with a line (on_time_line); bold_zero=False leaves it a plain
    grid line, for a chart with another reference line beside it."""
    vals = [float(v) for v in values if v is not None and not pd.isna(v)] + [0.0]
    lo, hi = min(vals) - pad, max(vals) + pad
    span = hi - lo
    step = 1 if span <= 7 else 2 if span <= 14 else 5 if span <= 35 else 10
    ticks = list(range(math.ceil(lo / step) * step, math.floor(hi / step) * step + 1, step))

    def word(t: int) -> str:
        if t == 0:
            return "<b>on time</b>" if bold_zero else "on time"
        return f"{abs(t)} min {'late' if t > 0 else 'early'}"

    return {
        "range": [lo, hi],
        "tickvals": ticks,
        "ticktext": [word(t) for t in ticks],
        "zeroline": False,
    }


def service_hour_key(h) -> int:
    """Sort key for hours of the day in service order: 4 am first, the after-midnight hours of
    late trips (12 am to 3 am) last, where they belong in a service day."""
    return (int(h) - 4) % 24


LATENESS_CHART_NOTE = (
    "Against the printed timetable, by the hour the bus was scheduled. The line is the typical "
    "bus (the median); below the dashed line = early. The shaded band is where 8 in 10 buses "
    "fell. Hover a point for the numbers. When each bus reached each stop is worked out from "
    "its GPS reports (see Data & methods)."
)


def in_parens(label: str) -> str:
    """A line's name as it reads inside a legend entry's brackets: "Route 11" -> "route 11",
    "All routes here" -> "all routes here"; names that start with a proper noun or a number
    ("EmX", "3. Olive & 11th") are kept as they are."""
    if label[:1].isupper() and label[1:2].islower() and label.split(" ")[0] in ("Route", "All"):
        return label[0].lower() + label[1:]
    return label


def as_name(label: str) -> str:
    """A line's name standing on its own in a legend: capitalised."""
    return label[:1].upper() + label[1:]


def band_runs(
    fig: go.Figure,
    x: list,
    lows: list,
    highs: list,
    keep: list[bool],
    color: str,
    name: str = "8 in 10 buses",
) -> None:
    """The shaded band where 8 in 10 buses fell, drawn only where `keep` is true (enough
    arrivals for a range): one band per unbroken run of such points, a short bar for a point
    on its own; one legend entry for them all."""
    runs: list[list[int]] = []
    for i, k in enumerate(keep):
        if not k:
            continue
        if runs and runs[-1][-1] == i - 1:
            runs[-1].append(i)
        else:
            runs.append([i])
    for j, run in enumerate(runs):
        xs = [x[i] for i in run]
        lo = [lows[i] for i in run]
        hi = [highs[i] for i in run]
        common = {
            "hoverinfo": "skip",
            # named for what it is the spread of; listed after the line it belongs to
            "name": name,
            "legendgroup": "band",
            "legendrank": 2,
            "showlegend": j == 0,
        }
        if len(run) == 1:
            fig.add_trace(
                go.Scatter(
                    x=[xs[0], xs[0]],
                    y=[lo[0], hi[0]],
                    mode="lines",
                    line={"color": color, "width": 12},
                    opacity=0.18,
                    **common,
                )
            )
        else:
            fig.add_trace(
                go.Scatter(
                    x=xs + xs[::-1],
                    y=hi + lo[::-1],
                    fill="toself",
                    fillcolor=color,
                    opacity=0.18,
                    mode="lines",
                    line_width=0,
                    **common,
                )
            )


def hourly_lines_chart(
    lines: list[dict],
    reference: pd.DataFrame | None = None,
    reference_label: str = "all routes",
    min_n: int = MIN_TYPICAL,
) -> go.Figure | None:
    """Typical minutes late by hour of day, one line per entry of `lines` (dicts with 'label',
    'df' (rows with hour_local, n, median_delay_s, p10_delay_s, p90_delay_s, optionally
    n_days), 'color' and optionally 'dash'). With one line, the band where 8 in 10 of its buses
    fell is drawn too, over the hours with MIN_RANGE arrivals; with several, the lines alone,
    so they can be compared. `reference` (same columns) is drawn as a grey line with dots, only
    over the hours the lines cover. None when no line has an hour with min_n arrivals."""
    kept = []
    for line in lines:
        d = line["df"]
        d = d[d["n"] >= min_n] if len(d) else d
        if d is not None and len(d):
            kept.append({**line, "df": d})
    if not kept:
        return None
    hours = sorted({int(h) for ln in kept for h in ln["df"]["hour_local"]}, key=service_hour_key)
    x_of = {h: hour_label(h) for h in hours}
    one = len(kept) == 1
    fig = go.Figure()
    on_time_line(fig)
    values: list[float] = []
    for ln in kept:
        d = ln["df"].assign(_k=ln["df"]["hour_local"].map(service_hour_key)).sort_values("_k")
        x = [x_of[int(h)] for h in d["hour_local"]]
        if one:
            band_runs(
                fig,
                x,
                list(d["p10_delay_s"] / 60),
                list(d["p90_delay_s"] / 60),
                list(d["n"] >= MIN_RANGE),
                ln["color"],
            )
            wide = d[d["n"] >= MIN_RANGE]
            values += list(wide["p10_delay_s"] / 60) + list(wide["p90_delay_s"] / 60)
        days = d["n_days"] if "n_days" in d else pd.Series([None] * len(d), index=d.index)
        hover = [
            (
                f"<b>{as_name(ln['label'])}</b>, {xx}<br>typical bus {fmt_delay(m)}"
                + (
                    f"<br>8 in 10 buses: {fmt_range(lo, hi)}"
                    if n >= MIN_RANGE
                    else f"<br>8 in 10 buses: shown from {MIN_RANGE} arrivals"
                )
                + f"<br>{int(n):,} arrivals"
                + (f" over {int(nd)} days" if pd.notna(nd) else "")
            )
            for xx, m, lo, hi, n, nd in zip(
                x,
                d["median_delay_s"],
                d["p10_delay_s"],
                d["p90_delay_s"],
                d["n"],
                days,
                strict=False,
            )
        ]
        fig.add_trace(
            go.Scatter(
                x=x,
                y=d["median_delay_s"] / 60,
                name="Typical bus" if one else as_name(ln["label"]),
                legendrank=1,
                mode="lines+markers",
                line={
                    "color": ln["color"],
                    "width": LINE_MAIN if one else LINE_ROUTE,
                    "dash": ln.get("dash", "solid"),
                },
                marker={"size": MARKER_MAIN if one else MARKER_REF},
                hovertext=hover,
                hoverinfo="text",
            )
        )
        values += list(d["median_delay_s"] / 60)
    if reference is not None and len(reference):
        # the comparison line only where the chosen lines have buses: the chart spans the hours
        # with data, not the whole service day
        ref = reference[(reference["n"] >= min_n) & reference["hour_local"].isin(hours)]
        ref = ref.assign(_k=ref["hour_local"].map(service_hour_key)).sort_values("_k")
        if len(ref):
            fig.add_trace(
                go.Scatter(
                    x=[x_of[int(h)] for h in ref["hour_local"]],
                    y=ref["median_delay_s"] / 60,
                    name=f"Typical bus ({in_parens(reference_label)})",
                    legendrank=3,
                    mode="lines+markers",
                    line={"color": REF_GREY, "width": LINE_REF},
                    marker={"size": MARKER_REF},
                    hovertext=[
                        f"<b>{as_name(reference_label)}</b>, {x_of[int(h)]}<br>typical bus "
                        f"{fmt_delay(v)}"
                        for h, v in zip(ref["hour_local"], ref["median_delay_s"], strict=False)
                    ],
                    hoverinfo="text",
                )
            )
            values += list(ref["median_delay_s"] / 60)
    fig.update_layout(
        xaxis={"type": "category", "categoryorder": "array", "categoryarray": list(x_of.values())},
        yaxis=minutes_axis(values),
        legend={"orientation": "h", "yanchor": "bottom", "y": 1.02, "x": 0, "xanchor": "left"},
        legend_title="",
        margin={"t": 30},
        height=400,
    )
    return fig


# the most a report card's table (every route at a stop, every stop on a route) takes up before
# it scrolls within itself, so a long one doesn't push the rest of the page down
REPORT_TABLE_HEIGHT = 360
# every bus at every stop: the name of that line wherever a chart shows it
NETWORK = "all routes and stops"


def _weighted_median(values: pd.Series, weights: pd.Series) -> float:
    order = values.sort_values().index
    cum = weights.loc[order].cumsum()
    return float(values.loc[order][cum >= cum.iloc[-1] / 2].iloc[0])


def trend_chart(scope_where: dict, wt: str | None = None, start: date | None = None) -> None:
    """The typical bus over time for one choice of route, direction and stop, with the band 8 in
    10 buses fell in, as on the chart by time of day: one point per day from
    marts.mart_trend_daily (all days, all data); per week once there are more than
    TREND_MAX_POINTS days, per month after that many weeks (then each point is the typical
    day's: the median of the days' typical buses, and the average of their ranges, weighted by
    arrivals). scope_where: route_id, direction_id, stop_id (None = all); wt and start: the
    page's days and period, which it follows like everything else on the page."""
    conds, params = [], []
    route = scope_where.get("route_id")
    # Without a stop or a direction, every route together and each route come in one result
    # (a row per route and day), and the route asked for is picked out here: choosing a
    # route on a page that has been drawn asks the database nothing.
    shared = scope_where.get("direction_id") is None and scope_where.get("stop_id") is None
    for col, flag in (
        ("route_id", "by_route"),
        ("direction_id", "by_direction"),
        ("stop_id", "by_stop"),
    ):
        v = scope_where.get(col)
        if shared and col == "route_id":
            continue
        if v is None:
            conds.append(f"not {flag}")
        else:
            conds.append(f"{flag} and {col} = %s")
            params.append(v)
    day_clause, day_params = day_sql(
        wt,
        "service_date",
        "(case extract(isodow from service_date) when 6 then 'saturday' when 7 then 'sunday' "
        "else 'weekday' end)",
    )
    try:
        daily = q(
            f"select {'by_route, route_id, ' if shared else ''}service_date as d, n, "
            "median_delay_s as median_delay, p10_delay_s as p10, p90_delay_s as p90 "
            f"from marts.mart_trend_daily where {' and '.join(conds)} and n >= 5 {day_clause} "
            f"{'and ' + since_sql(start) if start else ''} order by service_date",
            (*params, *day_params),
        )
        if shared:
            by_route = daily["by_route"].astype(bool)
            keep = (
                (by_route & (daily["route_id"].astype(str) == str(route))) if route else ~by_route
            )
            daily = daily[keep].drop(columns=["by_route", "route_id"]).reset_index(drop=True)
    except Exception:  # noqa: BLE001 — the table is being rebuilt
        daily = pd.DataFrame()
    if len(daily) < 2:
        st.caption("A trend needs at least two days with 5 or more arrivals for this choice.")
        return
    for c in ("median_delay", "p10", "p90"):
        daily[c] = daily[c].astype(float)
    days = (pd.Timestamp(daily["d"].max()) - pd.Timestamp(daily["d"].min())).days + 1
    unit = (
        "day" if days <= TREND_MAX_POINTS else "week" if days <= 7 * TREND_MAX_POINTS else "month"
    )
    if unit == "day":
        trend = daily
    else:
        freq = "W-MON" if unit == "week" else "MS"
        daily["d"] = pd.to_datetime(daily["d"])
        trend = (
            daily.groupby(pd.Grouper(key="d", freq=freq, label="left", closed="left"))
            .apply(
                lambda g: (
                    pd.Series(
                        {
                            "n": g["n"].sum(),
                            "median_delay": _weighted_median(g["median_delay"], g["n"]),
                            "p10": float((g["p10"] * g["n"]).sum() / g["n"].sum()),
                            "p90": float((g["p90"] * g["n"]).sum() / g["n"].sum()),
                        }
                    )
                    if len(g)
                    else None
                )
            )
            .dropna()
            .reset_index()
        )
    for c in ("median_delay", "p10", "p90"):
        trend[c] = trend[c].astype(float)
    when = {
        "day": lambda d: pd.Timestamp(d).strftime("%a %b %-d"),
        "week": lambda d: "Week of " + pd.Timestamp(d).strftime("%b %-d, %Y"),
        "month": lambda d: pd.Timestamp(d).strftime("%B %Y"),
    }[unit]
    x = list(pd.to_datetime(trend["d"]))
    fig = go.Figure()
    on_time_line(fig)
    # the band 8 in 10 buses fell in, drawn as on the chart by time of day
    fig.add_trace(
        go.Scatter(
            x=x + x[::-1],
            y=list(trend["p90"] / 60) + list(trend["p10"] / 60)[::-1],
            fill="toself",
            fillcolor=BRAND,
            opacity=0.18,
            mode="lines",
            line_width=0,
            hoverinfo="skip",
            name="8 in 10 buses",
            legendrank=2,
        )
    )
    fig.add_trace(
        go.Scatter(
            x=x,
            y=trend["median_delay"] / 60,
            mode="lines+markers",
            name="Typical bus",
            legendrank=1,
            line={"color": BRAND, "width": LINE_MAIN},
            marker={"size": MARKER_MAIN},
            hovertext=[
                f"<b>{when(d)}</b><br>typical bus {fmt_delay(m)}<br>8 in 10 buses: "
                f"{fmt_range(lo, hi)}<br>{int(n):,} arrivals"
                for d, m, lo, hi, n in zip(
                    trend["d"],
                    trend["median_delay"],
                    trend["p10"],
                    trend["p90"],
                    trend["n"],
                    strict=False,
                )
            ],
            hoverinfo="text",
        )
    )
    fig.update_layout(
        xaxis={"type": "date", "title": ""},
        yaxis=minutes_axis(list(trend["p10"] / 60) + list(trend["p90"] / 60)),
        legend={"orientation": "h", "yanchor": "bottom", "y": 1.02, "x": 0, "xanchor": "left"},
        legend_title="",
        margin={"t": 40},
        height=340,
    )
    show_chart(fig)


def stops_with_numbers(per: pd.DataFrame) -> pd.DataFrame:
    """lateness(..., "stop") with each stop's name, sign number and place, for the stops with at
    least 20 measured arrivals, by name."""
    names = q(f"""
        select stop_id, stop_name, stop_code, stop_lat as lat, stop_lon as lon
        from gtfs.stops where feed_version_id = {current_fv()}
    """)
    per = per.merge(names, on="stop_id", how="inner").rename(columns={"routes_here": "routes"})
    per["typical"] = per["median_delay_s"] / 60
    return per[per["n"] >= 20].sort_values("stop_name")


@section
def every_stop_card(
    start: date, wt: str | None, period: str, key: str = "every_stop", limit: int | None = None
) -> None:
    """'Every stop': every stop with enough arrivals (stops_with_numbers()) in a sortable table,
    each row opening the stop's report card, busiest first (the stops most riders use). With a
    limit (the Overview), just that many of the busiest, and a link to all of them."""
    with card(key):
        st.subheader(
            ("Busiest stops" if limit else "Every stop") + days_suffix(),
            help=f"{period}, stops with at least 20 measured arrivals, busiest first. Click a "
            "column heading to sort, again to reverse.",
        )
        with loading(key, 580 if limit else 520):  # with limit, a link under the table
            per = lateness(start, wt, "stop")
            if per.empty:
                if lateness(start, None, "overall").empty:
                    recomputing_note()
                else:
                    st.info("No scored arrivals in the selected period yet.")
                return
            rows_df = stops_with_numbers(per).sort_values("n", ascending=False)
            if limit:
                rows_df = rows_df.head(limit)
            lo, hi = range_scale(rows_df)
            link_table(
                [
                    {
                        "href": stop_link(r.stop_id),
                        # the routes go in the hover: a stop can have a dozen
                        "hover": f"{r.stop_name}: {int(r.n):,} arrivals measured"
                        + (
                            f" · routes {r.routes}"
                            if isinstance(r.routes, str) and r.routes
                            else ""
                        ),
                        "stop": f"{r.stop_name}" + (f" · #{r.stop_code}" if r.stop_code else ""),
                        **range_fields(
                            r.p10_delay_s,
                            r.median_delay_s,
                            r.p90_delay_s,
                            lo,
                            hi,
                            r.mean_abs_delay_s,
                        ),
                    }
                    for r in rows_df.itertuples()
                ],
                [
                    {"key": "stop", "label": "Stop", "width": "minmax(10em, 2fr)", "bold": True},
                    *range_columns(lo, hi),
                ],
                max_height=520,
                key=key,
                # no sort chosen: the rows stay busiest first, as given
                default_sort=None,
            )
            if limit:
                st.page_link("views/stops.py", label="See all stops →")


# ------------------------------------------------- one route and/or one stop per chart ----


class Scope:
    """What a chart is about: every route or one, at every stop or one (and on a route's report
    card, one direction). Names it for the chart's title."""

    def __init__(self, route_id=None, route_name=None, stop_id=None, stop_name=None, long_name=""):
        self.route_id, self.route_name = route_id, route_name
        self.stop_id, self.stop_name = stop_id, stop_name
        self.long_name = long_name

    def suffix(self, long: bool = False) -> str:
        """' on route 11 at Olive & 11th', ' on route 11', ' at Olive & 11th', or ''."""
        out = ""
        if self.route_id:
            out += f" on route {self.route_name}"
            if long and self.long_name and self.long_name != self.route_name:
                out += f" ({self.long_name})"
        if self.stop_id:
            out += f" at {self.stop_name}"
        return out

    def label(self) -> str:
        """'route 11 at Olive & 11th', 'all routes at Olive & 11th', 'route 11', or
        NETWORK: for the hover text of a chart's line."""
        if self.route_id:
            return f"route {self.route_name}" + (f" at {self.stop_name}" if self.stop_id else "")
        return f"all routes at {self.stop_name}" if self.stop_id else NETWORK

    def where(self, direction: int | None = None, prefix: str = "") -> tuple[str, tuple]:
        """A SQL condition (starting with ' and') on fct_stop_events-like columns, and its
        parameters."""
        sql, params = "", ()
        if self.route_id:
            sql += f" and {prefix}route_id = %s"
            params += (self.route_id,)
        if self.stop_id:
            sql += f" and {prefix}stop_id = %s"
            params += (self.stop_id,)
        if direction is not None:
            sql += f" and {prefix}direction_id = %s"
            params += (direction,)
        return sql, params


ALL_CHOICE = "__all__"
PREDICTIONS_LINK = "More about the predictions →"


@st.cache_data(ttl=3600, show_spinner=False, max_entries=200)
def route_order(
    route_id: str, direction: int, fv: int
) -> tuple[list[str], dict[tuple[str, int], int]]:
    """The order the bus reaches one route's stops in one direction (a stop visited twice on a
    trip, as on a loop, has two places), and each (stop_id, stop_sequence)'s place in it
    (eugene_bus_reliability/stop_order.py)."""
    while True:
        conn, kept = _connection()
        try:
            with conn.transaction():
                order, place_of = route_stop_order(conn, fv, str(route_id), int(direction))
            break
        except BaseException as exc:
            again = _went_away(conn, kept, exc)
            conn.close()
            if not again:
                raise
    _release(conn)
    return order, place_of


def place_join(route_id: str, direction: int, alias: str = "e") -> tuple[str, tuple]:
    """SQL giving each arrival on a route, in one direction, its place along the route
    (route_order) as `place`: a join, and its parameters. An arrival whose stop number the
    timetable doesn't have (an older timetable) takes its stop's first place."""
    order, place_of = route_order(route_id, direction, current_fv())
    first: dict[str, int] = {}
    for i, sid in enumerate(order):
        first.setdefault(sid, i)
    keys = sorted(place_of)
    sql = f"""
        left join unnest(%s::text[], %s::int[], %s::int[]) as pl(stop_id, seq, place)
          on pl.stop_id = {alias}.stop_id::text and pl.seq = {alias}.stop_sequence
        left join unnest(%s::text[], %s::int[]) as pf(stop_id, place)
          on pf.stop_id = {alias}.stop_id::text"""
    params = (
        [k[0] for k in keys],
        [k[1] for k in keys],
        [place_of[k] for k in keys],
        list(first),
        list(first.values()),
    )
    return sql, params


def route_stops() -> pd.DataFrame:
    """Every route's stops (both directions together), each route's in the order its stop
    numbers run. One result for all routes: a route's own list is picked out of it
    (stop_choices), so choosing a route asks the database nothing."""
    return q(
        f"""
        select t.route_id, s.stop_id, s.stop_name, s.stop_code, min(st.stop_sequence) as seq
        from gtfs.stop_times st
        join gtfs.trips t on t.trip_id = st.trip_id and t.feed_version_id = st.feed_version_id
        join gtfs.stops s on s.stop_id = st.stop_id and s.feed_version_id = st.feed_version_id
        where st.feed_version_id = {current_fv()}
        group by 1, 2, 3, 4 order by 1, 5, 3
        """
    )


def stop_choices(route_id: str | None, direction: int | None) -> pd.DataFrame:
    """The stops a stop list offers: on one route in the order the bus reaches them (in one
    direction labelled '3. Olive & 11th'); else every stop, busiest first; labelled
    'Olive & 11th · #1234' unless numbered."""
    fv = current_fv()
    if route_id:
        if direction is None:
            every = route_stops()
            df = every[every["route_id"].astype(str) == str(route_id)]
            df = df.drop(columns="route_id").reset_index(drop=True)
        else:
            df = q(
                f"""
                select s.stop_id, s.stop_name, s.stop_code, min(st.stop_sequence) as seq
                from gtfs.stop_times st
                join gtfs.trips t
                  on t.trip_id = st.trip_id and t.feed_version_id = st.feed_version_id
                join gtfs.stops s
                  on s.stop_id = st.stop_id and s.feed_version_id = st.feed_version_id
                where st.feed_version_id = {fv} and t.route_id = %s and t.direction_id = %s
                group by 1, 2, 3 order by 4, 2
                """,
                (route_id, direction),
            )
        df = readable_stop_names(df)
        if direction is not None:
            # in the order the bus reaches them, numbered by their place along the route as in
            # the route's table and chart (on a loop the first stop's second visit, at the end,
            # has a number of its own there but is one choice here)
            order, _ = route_order(route_id, direction, fv)
            first: dict[str, int] = {}
            for i, sid in enumerate(order):
                first.setdefault(sid, i + 1)
            df["no"] = [first.get(str(s), 9999) for s in df["stop_id"]]
            df = df.sort_values(["no", "seq"]).reset_index(drop=True)
            df["label"] = [f"{no}. {n}" for no, n in zip(df["no"], df["stop_name"], strict=False)]
            return df
    else:
        # every stop, busiest first (most scheduled bus visits in the timetable in force), so the
        # stops most riders use come first and odd ones last; typing still finds any stop
        df = readable_stop_names(
            q(
                f"""
                select s.stop_id, s.stop_name, s.stop_code,
                       count(st.stop_id) as visits,
                       (s.stop_name ilike 'approaching %%'
                        or s.stop_name ilike '%%arrival zone%%') as not_for_riders
                from gtfs.stops s
                left join gtfs.stop_times st
                  on st.stop_id = s.stop_id and st.feed_version_id = s.feed_version_id
                where s.feed_version_id = {fv} and s.location_type = 0
                group by 1, 2, 3
                order by not_for_riders, visits desc, s.stop_name
                """
            )
        )
        df["label"] = [
            n + (f" · #{c}" if c else "")
            for n, c in zip(df["stop_name"], df["stop_code"], strict=False)
        ]
        return df
    # one route, both directions: still roughly in the order the bus reaches them (each stop at
    # its earliest place on the route), not by name
    df["label"] = [
        n + (f" · #{c}" if c else "")
        for n, c in zip(df["stop_name"], df["stop_code"], strict=False)
    ]
    return df


def scope_from_address() -> None:
    """For a page whose cards share one choice of route and stop (scope_picker) and keep it
    in the page's address: called before the cards, so that a link or bookmark with a choice
    (?route=, ?stop=) opens with it in every card, not only the one that writes it there."""
    if "_scope_route" not in st.session_state:
        st.session_state["_scope_route"] = st.query_params.get("route") or ALL_CHOICE
    if "_scope_stop" not in st.session_state:
        st.session_state["_scope_stop"] = st.query_params.get("stop") or ALL_CHOICE


# The sections that offer the page's choice of route and stop, in the order pages have them.
SCOPE_CARDS = ("times_of_day_card", "predictions_card", "trend_card")


def _scope_chosen(widget: str, what: str, card: str) -> None:
    """A route or a stop chosen in one of a page's cards is the page's choice: every card
    that offers it is drawn again and shows it (their sections have keys: section()), the
    one it was chosen in first."""
    st.session_state[f"_scope_{what}"] = st.session_state.get(widget)
    on_page = st.session_state.get("_scope_cards") or ()
    cards = [card] + [c for c in SCOPE_CARDS if c in on_page and c != card]
    if len(cards) > 1:
        st.rerun(cards)


def scope_picker(
    key: str,
    fixed_route: tuple[str, str] | None = None,
    fixed_stop: tuple[str, str] | None = None,
    direction: int | None = None,
    in_address: bool = False,
    shared: str | None = None,
) -> Scope:
    """The one choice every chart of a route and/or stop offers, the same everywhere: the route
    buttons (All routes first), then a stop list you can type into (All stops first), each
    showing one thing at a time. On a route's report card (fixed_route: (route_id, name)) only
    the stop list, along the route in `direction`; on a stop's (fixed_stop: (stop_id, name))
    only the routes that serve it. in_address: the choice is kept in the page's address
    (?route=, ?stop=), so it can be bookmarked and shared. shared (the key of the section
    the card is drawn in): the choice is the page's, as its period and days are. The page's
    other cards offer the same buttons and list, all showing the same choice, and one made
    in any of them changes them all."""
    fv = current_fv()
    if shared:
        st.session_state.setdefault("_scope_cards", set()).add(shared)
    route_id = route_name = None
    long_name = ""
    if fixed_route:
        route_id, route_name = fixed_route
    else:
        if fixed_stop:
            routes = q(
                f"""
                select distinct r.route_id, r.route_short_name, r.route_long_name
                from gtfs.stop_times st
                join gtfs.trips t on t.trip_id = st.trip_id and t.feed_version_id = st.feed_version_id
                join gtfs.routes r on r.route_id = t.route_id and r.feed_version_id = t.feed_version_id
                where st.feed_version_id = {fv} and st.stop_id = %s
                """,
                (fixed_stop[0],),
            )
        else:
            routes = routes_by_service()
        # offered even where one route serves the stop: "All routes here" and that route then
        # show the same, but the choice looks the same on every page and says what is shown
        rkey = f"{key}_route"
        if shared and "_scope_route" in st.session_state:  # chosen on this page, in any card
            st.session_state[rkey] = st.session_state["_scope_route"]
        route_id = route_picker(
            routes,
            key=rkey,
            all_label="All routes here" if fixed_stop else "All routes",
            query_param="route" if in_address else None,
            on_change=_scope_chosen if shared else None,
            args=(rkey, "route", shared) if shared else None,
        )
        if not route_id and not fixed_stop:
            route_stops()  # asked for now: a route chosen next finds its stop list there
        if route_id:
            row = routes[routes["route_id"].astype(str) == str(route_id)].iloc[0]
            route_name = str(row["route_short_name"])
            long_name = str(row.get("route_long_name") or "")
    stop_id = stop_name = None
    if fixed_stop:
        stop_id, stop_name = fixed_stop
    else:
        stops = stop_choices(route_id, direction)
        label_of = dict(zip(stops["stop_id"].astype(str), stops["label"], strict=False))
        name_of = dict(zip(stops["stop_id"].astype(str), stops["stop_name"], strict=False))
        options = [ALL_CHOICE, *label_of]
        skey = f"{key}_stop"
        if shared and "_scope_stop" in st.session_state:  # chosen on this page, in any card
            st.session_state[skey] = st.session_state["_scope_stop"]
        elif skey not in st.session_state and in_address:
            wanted = st.query_params.get("stop")
            st.session_state[skey] = wanted if wanted in label_of else ALL_CHOICE
        if st.session_state.get(skey) not in options:  # not on the newly chosen route
            st.session_state[skey] = ALL_CHOICE
            if shared:
                st.session_state["_scope_stop"] = ALL_CHOICE
        everywhere = (
            "All stops on this route"
            if fixed_route
            else (f"All stops on route {route_name}" if route_id else "All stops")
        )
        picked = st.selectbox(
            "Stop (type to search)",
            options,
            format_func=lambda s: everywhere if s == ALL_CHOICE else label_of[s],
            key=skey,
            on_change=_scope_chosen if shared else None,
            args=(skey, "stop", shared) if shared else None,
        )
        if picked != ALL_CHOICE:
            stop_id, stop_name = picked, name_of[picked]
        if in_address:
            address_param("stop", stop_id)
    return Scope(route_id, route_name, stop_id, stop_name, long_name)


def lateness_title(scope: Scope) -> str:
    """The title of every 'when are the buses late' chart (Overview, report cards), naming the
    route and stop chosen: the chart shows both the typical bus and the spread."""
    return f"Lateness by time of day{scope.suffix()}{days_suffix()}"


def scoped_lateness(
    start: date, wt: str | None, scope: Scope, direction: int | None = None
) -> tuple[pd.Series | None, pd.DataFrame]:
    """(overall row, rows by hour) of lateness against the timetable for a page's filters and a
    scope. Every route together and single routes come from the precomputed table
    (marts.mart_lateness); anything narrower (a stop, a direction) from that scope's arrivals."""
    if scope.stop_id is None and direction is None:
        level = ("route", "route_hour") if scope.route_id else ("overall", "hour")
        tot, hourly = lateness(start, wt, level[0]), lateness(start, wt, level[1])
        if scope.route_id:
            tot = tot[tot["route_id"].astype(str) == str(scope.route_id)]
            hourly = hourly[hourly["route_id"].astype(str) == str(scope.route_id)]
        return (tot.iloc[0] if len(tot) else None), hourly
    clause, params = day_sql(wt)
    where, wparams = scope.where(direction)
    df = q(
        f"""
        select hour_local, count(*) as n,
               percentile_cont(0.5) within group (order by delay_s) as median_delay_s,
               percentile_cont(0.1) within group (order by delay_s) as p10_delay_s,
               percentile_cont(0.9) within group (order by delay_s) as p90_delay_s,
               avg(abs(delay_s)) as mean_abs_delay_s,
               count(distinct service_date) as n_days
        from marts.fct_stop_events
        where status is not null and {since_sql(start)} {where} {clause}
        group by grouping sets ((), (hour_local))
        """,
        (*wparams, *params),
    )
    for c in ("median_delay_s", "p10_delay_s", "p90_delay_s"):
        df[c] = df[c].astype(float)
    tot = df[df["hour_local"].isna()]
    hourly = df[df["hour_local"].notna()].astype({"hour_local": int})
    return (tot.iloc[0] if len(tot) and int(tot["n"].iloc[0]) else None), hourly


# The height of these three cards' content (title, choices, chart), for the placeholder that
# holds its place; scope_room() adds the choices a card offers.
TIMES_OF_DAY_HEIGHT = 458
TREND_HEIGHT = 398
PREDICTIONS_HEIGHT = 575


def scope_room(fixed_route, fixed_stop) -> int:
    """The height scope_picker() takes: the route buttons unless the route is fixed (every
    route's buttons fill three rows on a phone, one stop's routes one row), the stop list
    unless the stop is."""
    buttons = 0 if fixed_route else (146 if is_mobile() and not fixed_stop else 61)
    return buttons + (0 if fixed_stop else 91)


# The three cards below are about one choice of route and stop, and a page that has them has
# all three: the choice is the page's (scope_picker, shared), so their sections have keys.
@section(key="times_of_day_card")
def times_of_day_card(
    key: str,
    start: date,
    wt: str | None,
    period: str,
    fixed_route: tuple[str, str] | None = None,
    fixed_stop: tuple[str, str] | None = None,
    direction: int | None = None,
    help_extra: str = "",
    headline: bool = False,
    in_address: bool = False,
) -> None:
    """'Lateness by time of day …': the typical bus and the 8-in-10 band by the hour it
    was scheduled, for one choice of route and stop (scope_picker), named in the title. With
    headline, the four headline numbers for that choice above the chart (the Overview)."""
    with (
        card(key),
        loading(
            key,
            TIMES_OF_DAY_HEIGHT
            + (headline_height() + 18 if headline else 0)
            + scope_room(fixed_route, fixed_stop),
        ),
    ):
        title = st.container()
        scope = scope_picker(
            key, fixed_route, fixed_stop, direction, in_address, shared="times_of_day_card"
        )
        title.subheader(
            lateness_title(scope),
            help=LATENESS_CHART_NOTE + f" {period[0].upper() + period[1:]}{help_extra}.",
        )
        tot, hourly = scoped_lateness(start, wt, scope, direction)
        if headline:
            if tot is None and not (scope.route_id or scope.stop_id):
                # nothing at all: the analysis is being rebuilt after an update
                if lateness(start, None, "overall").empty:
                    recomputing_note()
                    return
            with st.container(key=f"headline_{key}"):
                headline_metrics(
                    tot,
                    today_lateness(route_id=scope.route_id, stop_id=scope.stop_id),
                    start,
                    " vs timetable",
                )
        fig = hourly_lines_chart([{"label": scope.label(), "df": hourly, "color": BRAND}])
        if fig is None:
            st.caption(not_enough(start, wt))
        else:
            show_chart(fig)


@section(key="trend_card")
def trend_card(
    key: str,
    fixed_route: tuple[str, str] | None = None,
    fixed_stop: tuple[str, str] | None = None,
    direction: int | None = None,
    help_extra: str = "",
) -> None:
    """'Lateness over time …': the typical bus over time for one choice of route and stop."""
    with card(key), loading(key, TREND_HEIGHT + scope_room(fixed_route, fixed_stop)):
        title = st.container()
        scope = scope_picker(key, fixed_route, fixed_stop, direction, shared="trend_card")
        title.subheader(
            f"Lateness over time{scope.suffix()}{days_suffix()}",
            help=TREND_HELP + help_extra,
        )
        trend_chart(
            {"route_id": scope.route_id, "direction_id": direction, "stop_id": scope.stop_id},
            current_days(),
            current_start(),
        )


def prediction_scope_rows(
    start: date, wt: str | None, scope: Scope, direction: int | None = None
) -> pd.DataFrame:
    """prediction_off()'s rows (route_id null: the scope as a whole) for one choice of route,
    stop and direction: from the per-route table where that's enough, else the per-stop one."""
    if not scope.stop_id and direction is None:
        off = prediction_off(start, wt)
        if off.empty:
            return off
        if scope.route_id:
            off = off[off["route_id"].astype(str) == str(scope.route_id)]
        else:
            off = off[off["route_id"].isna()]
        return off.assign(route_id=None)
    clause, wt_params = day_sql(wt)
    where, params = scope.where(direction)
    # One direction of a route, every stop: the per-stop rows already added up
    # (mart_prediction_direction_daily: a few hundred rows a day, where adding them up here
    # took 1 to 6 s). Until the first update after that table was introduced has built it,
    # and for a stop, the per-stop table.
    table = "mart_prediction_stop_daily"
    try:
        if scope.route_id and not scope.stop_id and direction is not None:
            added_up = "marts.mart_prediction_direction_daily"
            if q(f"select to_regclass('{added_up}') is not null as ok")["ok"][0]:
                table = "mart_prediction_direction_daily"
        return q(
            f"""
            select basis, ahead_min, null::text as route_id, sum(n) as n,
                   sum(sum_abs_s)::float8 / nullif(sum(n), 0) as mean_abs_s,
                   {SIGNED_COUNT_SUMS}
            from marts.{table}
            where {since_sql(start)} {where} {clause}
            group by 1, 2
            """,
            (*params, *wt_params),
        )
    except Exception:  # noqa: BLE001 — the table is being rebuilt
        return pd.DataFrame()


@section(key="predictions_card")
def predictions_card(
    key: str,
    start: date,
    wt: str | None,
    period: str,
    fixed_route: tuple[str, str] | None = None,
    fixed_stop: tuple[str, str] | None = None,
    direction: int | None = None,
    help_extra: str = "",
    link: bool = True,
) -> None:
    """'Prediction accuracy …' for one choice of route and stop: the prediction by
    how many minutes away it said, and the printed timetable on the same arrivals."""
    with card(key), loading(key, PREDICTIONS_HEIGHT + scope_room(fixed_route, fixed_stop)):
        title = st.container()
        scope = scope_picker(key, fixed_route, fixed_stop, direction, shared="predictions_card")
        title.subheader(
            f"Prediction accuracy{scope.suffix()}{days_suffix()}",
            # links from the Predictions page's tables open a report card here (#predictions)
            anchor="predictions",
            help=PREDICTION_OFF_NOTE + f" {period[0].upper() + period[1:]}{help_extra}.",
        )
        # Streamlit jumps to #predictions as soon as the heading appears, but the charts above
        # it are still being drawn and push it down; so jump again once the page has finished
        st.html(
            "<script>(function () { if (location.hash !== '#predictions' || window.__ebwJumped)"
            " return; window.__ebwJumped = true; let tries = 0; const t = setInterval(() => {"
            " const app = document.querySelector('.stApp'); const el ="
            " document.getElementById('predictions'); tries += 1;"
            " if ((app && app.getAttribute('data-test-script-state') !== 'running' && el)"
            " || tries > 75) { clearInterval(t); if (el) setTimeout(() =>"
            " el.scrollIntoView({block: 'start'}), 400); } }, 200); })();</script>",
            unsafe_allow_javascript=True,
        )
        rows = prediction_scope_rows(start, wt, scope, direction)
        fig = (
            None
            if rows.empty
            else countdown_off_chart(
                rows,
                {},
                [ALL_ROUTES],
                all_label=as_name(scope.label()),
                colors={ALL_ROUTES: BRAND},
            )
        )
        if fig is None:
            st.caption(not_enough(start, wt, "measured arrivals with a prediction"))
        else:
            show_chart(fig)
        if link:
            params = {k: v for k, v in (("route", scope.route_id), ("stop", scope.stop_id)) if v}
            st.page_link("views/accuracy.py", label=PREDICTIONS_LINK, query_params=params)


# One point per day in "Lateness over time"; per week once there's more than this many days
# of data, per month once there's more than this many weeks, so the chart stays readable.
TREND_MAX_POINTS = 120
TREND_HELP = (
    "The typical bus against the timetable, and the range 8 in 10 buses fell in (the shading), "
    "all days, one point per day: per week once there "
    f"are more than {TREND_MAX_POINTS} days of data, per month after {TREND_MAX_POINTS} weeks "
    "(then each point is the typical day's). "
    "Points with fewer than 5 arrivals are left out. Follows the period and days buttons, like "
    "everything else on the page; choose All data for the longest view."
)


def fmt_range(p10, p90) -> str:
    """The range 8 in 10 buses fell in, in whole minutes against the timetable: '−1 to 6 min'
    (negative = early; no plus sign, which read as 'ahead' rather than 'late')."""
    if p10 is None or p90 is None or pd.isna(p10) or pd.isna(p90):
        return ""

    def m(v: float) -> str:
        r = round(float(v) / 60)
        return f"{r:d}".replace("-", "−")

    return f"{m(p10)} to {m(p90)} min"


RANGE_HELP = (
    "Where 8 in 10 buses fell, in minutes against the timetable (negative = early): the "
    "earliest tenth and the latest tenth of buses are outside it."
)


# ------------------------------------------------------------- clickable tables ----

# every other row of a table, so a row can be followed across: a shade lighter than the
# header's, darker than the white of the rest
ROW_STRIPE = "#f5f7fa"


def range_strip(p10, med, p90, lo: float, hi: float) -> str:
    """A small horizontal picture of where 8 in 10 buses fell (p10 to p90, seconds) with a tick at
    the typical bus and a dashed line at on time (0), on a shared scale lo..hi (minutes)."""
    if any(v is None or pd.isna(v) for v in (p10, med, p90)):
        return ""

    def x(v: float) -> float:  # percent of the strip's width
        return max(0.0, min(100.0, (v / 60 - lo) / (hi - lo) * 100))

    # plain positioned spans (st.html's sanitiser removes inline SVG), placed in percent so the
    # strip can shrink to fit a phone; the shared styles are the ebw-x classes above
    zero, a, b, m = x(0.0), x(p10), x(p90), x(med)
    return (
        "<span class='ebw-x'>"
        f"<span class='ebw-x1' style='left:{a:.1f}%;width:max(2px,{b - a:.1f}%)'></span>"
        # on time, drawn over the range so it shows where on time falls within it
        f"<span class='ebw-x0' style='left:{zero:.1f}%'></span>"
        f"<span class='ebw-x2' style='left:calc({m:.1f}% - 2px)'></span></span>"
    )


def _sort_key(v):
    """Numbers by value, text as people read route numbers (2 before 10); blanks go last."""
    if v is None or (isinstance(v, float) and math.isnan(v)):
        return (2, 0, "")
    if isinstance(v, (int, float)):
        return (0, float(v), "")
    t = str(v)
    return (1, len(t) if t[:1].isdigit() else 99, t.lower())


def link_table(
    rows: list[dict],
    columns: list[dict],
    max_height: int = 460,
    key: str = "t",
    default_sort: str | None = None,
    go_label: str = "Report",
) -> None:
    """A table whose every row is a link (click anywhere on it) and whose columns sort when
    their header is clicked (again to reverse), without reloading the page.

    rows: dicts with 'href' (optional; without it the row is not a link), 'hover' (optional
    text shown when the pointer rests on the row), and one entry per column key.
    columns: dicts with 'key', 'label', 'width' (CSS grid track), and optionally 'num'
    (centred, as are 'html' columns), 'bold', 'html' (value is HTML), 'help'
    (header tooltip), 'sort' (the row entry to sort by, if not the shown value; None in the
    column dict means the column doesn't sort) and 'first' ('asc' or 'desc': the direction of
    the first click; numbers default to latest/largest first).
    key: unique per page, so two tables' sort buttons don't interfere. Links carry the page's
    period and days filters along, so the next page opens with the same choice."""
    # rows that open another page end in "Report →" (go_label), in the green of every link to
    # another page
    linked = any(r.get("href") for r in rows)
    # a fixed-width column grows to fit its heading or a longer value rather than spilling
    # into the next column (flexible ones, minmax/fr, already do)
    tracks = " ".join(
        c["width"]
        if ("fr" in c["width"] or "minmax" in c["width"])
        else f"minmax(max-content, {c['width']})"
        for c in columns
    ) + (" max-content" if linked else "")
    go_cell = f"<div class='ebw-go'><span class='ebw-go-t'>{html_escape(go_label)} </span>→</div>"

    tid = "ebw-" + re.sub(r"[^a-z0-9]", "", key.lower())
    qs = filter_query()

    def cell(c: dict, value) -> str:
        cls = []
        if c.get("num"):
            cls.append("ebw-n")
        if c.get("bold"):
            cls.append("ebw-k")
        text = (
            ""
            if value is None or (not isinstance(value, str) and pd.isna(value))
            else (str(value) if c.get("html") else html_escape(str(value)))
        )
        return f"<div class='{' '.join(cls)}'>{text}</div>"

    # each sortable column: its rows' rank ascending, as a CSS variable per row
    sortable = [j for j, c in enumerate(columns) if c.get("sort", c["key"]) is not None]
    ranks: dict[int, list[int]] = {}
    for j in sortable:
        field = columns[j].get("sort", columns[j]["key"])
        order = sorted(range(len(rows)), key=lambda i, f=field: _sort_key(rows[i].get(f)))
        rank = [0] * len(rows)
        for pos, i in enumerate(order):
            rank[i] = pos
        ranks[j] = rank
    n = len(rows)

    css = []
    radios = []
    head = []
    for j, c in enumerate(columns):
        cls = "ebw-left" if not (c.get("num") or c.get("html")) else ""
        label = html_escape(c["label"])
        tip = html_escape(c.get("help", ""))
        if j not in ranks:
            head.append(f"<div class='{cls}' title='{tip}'>{label}{c.get('axis', '')}</div>")
            continue
        first = c.get("first", "desc" if c.get("num") or c.get("html") else "asc")
        other = "asc" if first == "desc" else "desc"
        rid = f"{tid}-{j}"
        for d in ("asc", "desc"):
            checked = " checked" if default_sort == f"{c['key']}:{d}" else ""
            radios.append(
                f"<input type='radio' class='ebw-sr' name='{tid}' id='{rid}-{d}'{checked}>"
            )
            var = f"--{'a' if d == 'asc' else 'd'}{j}"
            arrow = "▲" if d == "asc" else "▼"
            # rows in this order, shaded every other one in it
            css.append(
                f"#{rid}-{d}:checked ~ .ebw-t .ebw-r:not(.ebw-h) "
                f"{{ order: var({var}); --z: var(--z{var[2:]}); }}"
                f"#{rid}-{d}:checked ~ .ebw-t .{rid}-h::after "
                f"{{ content: ' {arrow}'; color: {BRAND}; }}"
            )
        css.append(
            f".ebw-h label.{rid}-2 {{ display: none; }}"
            f"#{rid}-{first}:checked ~ .ebw-t .ebw-h label.{rid}-1 {{ display: none; }}"
            f"#{rid}-{first}:checked ~ .ebw-t .ebw-h label.{rid}-2 {{ display: flex; }}"
        )
        head.append(
            f"<div class='{cls} ebw-hc' title='{tip}'>"
            f"<label for='{rid}-{first}' class='{rid}-1'><span class='ebw-so {rid}-h'>{label}"
            f"</span></label><label for='{rid}-{other}' class='{rid}-2'>"
            f"<span class='ebw-so {rid}-h'>{label}</span></label>{c.get('axis', '')}</div>"
        )

    def shade(place: int) -> str:
        return ROW_STRIPE if place % 2 else "#fff"

    def row(i: int, r: dict) -> str:
        # the column widths come from the table (CSS variables are inherited); each row's place
        # in every order it can be sorted in, and its shade there (every other row, as placed)
        style = [f"--p:{shade(i)}"]
        for j, rank in ranks.items():
            style.append(
                f"--a{j}:{rank[i]};--d{j}:{n - 1 - rank[i]};"
                f"--za{j}:{shade(rank[i])};--zd{j}:{shade(n - 1 - rank[i])}"
            )
        tip = f" title='{html_escape(r['hover'])}'" if r.get("hover") else ""
        body = "".join(cell(c, r.get(c["key"])) for c in columns)
        if linked:
            body += go_cell if r.get("href") else "<div></div>"
        if r.get("href"):
            href = with_filters(r["href"], qs)
            return (
                f"<a class='ebw-r' href='{html_escape(href)}' target='_self'{tip} "
                f"style='{';'.join(style)}'>{body}</a>"
            )
        return f"<div class='ebw-r'{tip} style='{';'.join(style)}'>{body}</div>"

    st.html(
        "<style>"
        + "".join(css)
        + "</style>"
        + "".join(radios)
        + f"<div class='ebw-t' style='max-height:{max_height}px;--cols:{tracks};"
        + "'>"
        + "<div class='ebw-r ebw-h'>"
        + "".join(head)
        + ("<div></div>" if linked else "")
        + "</div>"
        + "".join(row(i, r) for i, r in enumerate(rows))
        + "</div>"
    )


def range_cell(p10, med, p90, lo: float, hi: float) -> str:
    """The 'usual range' cell of a link_table: the strip and the numbers (a note instead
    where there were too few buses for a range: p10 or p90 missing)."""
    if pd.isna(p10) or pd.isna(p90):
        return f"<span class='ebw-s'>needs {MIN_RANGE} buses</span>"
    return (
        f"<span class='ebw-g'>{range_strip(p10, med, p90, lo, hi)}"
        f"<span class='ebw-s'>{html_escape(fmt_range(p10, p90))}</span></span>"
    )


def range_scale(df: pd.DataFrame, lo_col: str = "p10_delay_s", hi_col: str = "p90_delay_s"):
    """A shared minutes scale for a table's range strips: just around the data, 0 in, so the
    strips fill the column.
    With many rows, the scale covers the earliest and latest 5% of rows' ends only, so a few
    extreme stops don't squeeze everyone else's strip into a sliver; a strip beyond the scale
    runs to the column's edge (its numbers beside it give its real range)."""
    if df.empty:
        return -2.0, 8.0
    lows, highs = df[lo_col].astype(float) / 60, df[hi_col].astype(float) / 60
    if len(df) >= 20:
        low, high = float(lows.quantile(0.05)), float(highs.quantile(0.95))
    else:
        low, high = float(lows.min()), float(highs.max())
    pad = 0.04 * (max(1.0, high) - min(0.0, low))  # room for the tick at either end
    return min(0.0, low) - pad, max(1.0, high) + pad


def range_fields(p10, med, p90, lo: float, hi: float, mean_abs=None) -> dict:
    """A table row's entries for range_columns(): minutes off on average, the typical bus, and
    the 8-in-10 strip (which sorts by how wide the range is: the most predictable first)."""
    spread = None if pd.isna(p10) or pd.isna(p90) else float(p90 - p10)
    off = None if mean_abs is None or pd.isna(mean_abs) else float(mean_abs)
    return {
        "off": fmt_off(off) if off is not None else "",
        "off_s": off,
        "typical": fmt_delay(med),
        "typical_s": None if pd.isna(med) else float(med),
        "range": range_cell(p10, med, p90, lo, hi),
        "range_s": spread,
    }


def range_columns(lo: float, hi: float) -> list[dict]:
    """The columns every reliability table shares, in this order: minutes off on average,
    the typical bus, the 8-in-10 strip."""
    return [
        {
            "key": "off",
            "label": "Minutes off",
            "width": "6.4em",
            "num": True,
            "help": OFF_HELP + " Sorts the closest to the timetable first.",
            "sort": "off_s",
            "first": "asc",
        },
        {
            "key": "typical",
            "label": "Typical bus",
            "width": "7.2em",
            "num": True,
            "help": TYPICAL_HELP + " Sorts latest first.",
            "sort": "typical_s",
            "first": "desc",
        },
        {
            "key": "range",
            "label": "8 in 10 buses",
            "width": "minmax(13em, 2fr)",
            "html": True,
            "help": RANGE_HELP + " The dashed line is on time; the dark tick is the typical bus; "
            "the numbers beside it are the range in minutes against the timetable. Sorts the "
            "narrowest range (the most predictable) first.",
            "sort": "range_s",
            "first": "asc",
        },
    ]


def fmt_off(seconds) -> str:
    """Average minutes off the timetable, early or late alike: '1.4 min'."""
    return "—" if seconds is None or pd.isna(seconds) else f"{float(seconds) / 60:.1f} min"


OFF_HELP = (
    "On average, how many minutes from the timetable the buses were, early or late alike (a "
    "bus 2 minutes early and one 2 minutes late both count as 2). Lower is better."
)


def headline_metrics(
    tot, today: pd.DataFrame, start: date, what: str = "", today_help: str = ""
) -> None:
    """The four numbers at the top of the Overview and of every report card: the typical bus,
    the 8-in-10 range, minutes off on average, and today so far. `tot`: a row with n,
    median_delay_s, p10_delay_s, p90_delay_s, mean_abs_delay_s (None: nothing measured);
    `today`: today_lateness()."""
    n = int(tot["n"] or 0) if tot is not None else 0
    n_today = int(today["n"].iloc[0]) if len(today) else 0
    c1, c2, c3, c4 = st.columns(4)
    c1.metric(
        f"Typical bus{what}",
        fmt_delay(tot["median_delay_s"]) if n else "—",
        help=TYPICAL_HELP + f" {n:,} arrivals measured since {fmt_date(start)}.",
    )
    c2.metric(
        "8 in 10 buses",
        fmt_range(tot["p10_delay_s"], tot["p90_delay_s"]) if n else "—",
        help=RANGE_HELP,
    )
    c3.metric(
        "Minutes off, on average",
        fmt_off(tot["mean_abs_delay_s"]) if n else "—",
        help=OFF_HELP,
    )
    c4.metric(
        "Today so far",
        fmt_delay(today["median_delay_s"].iloc[0]) if n_today >= 10 else "—",
        help=(today_help or "The typical bus today, as of the latest update (every 15 minutes)")
        + (f", from {n_today:,} arrivals." if n_today else "; none measured yet."),
    )


def headline_height() -> int:
    """The height of the four headline numbers, for the placeholder that holds their place: in
    a row, or two by two on a phone."""
    return 209 if is_mobile() else 104


@section
def headline_card(
    key: str,
    start: date,
    wt: str | None,
    scope: Scope,
    direction: int | None = None,
    what: str = "",
) -> None:
    """The four headline numbers of a report card (headline_metrics), each in a tile, for the
    route (in one direction) or stop the page is about."""
    # a long label ("Typical bus on this route vs timetable") takes a second line in a row of four
    height = headline_height() + (17 if len(what) > 22 and not is_mobile() else 0)
    with st.container(key=f"headline_{key}"), loading(f"{key}_headline", height):
        tot, _ = scoped_lateness(start, wt, scope, direction)
        today = today_lateness(route_id=scope.route_id, stop_id=scope.stop_id, direction=direction)
        headline_metrics(tot, today, start, what)


def service_today() -> date:
    """Today's service date in Eugene: trips after midnight count to the day before until 3 am."""
    return (pd.Timestamp.now(tz=LOCAL_TZ) - pd.Timedelta(hours=3)).date()


def today_lateness(
    group_by_route: bool = False, route_id=None, stop_id=None, direction: int | None = None
) -> pd.DataFrame:
    """Lateness against the timetable so far today (as of the latest analysis build), overall or
    per route, optionally for one route (in one direction) and/or stop. A row per route with
    group_by_route; else one row, or none where nothing has been measured today."""
    if not stop_id and direction is None:
        # every route together and each route, in one result: choosing a route on a page
        # that has been drawn asks the database nothing
        df = q(
            f"""
            select route_id, grouping(route_id) = 0 as one_route, count(*) as n,
                   percentile_cont(0.5) within group (order by delay_s) as median_delay_s
            from marts.fct_stop_events
            where status is not null and service_date = {SERVICE_TODAY_SQL}
            group by grouping sets ((), (route_id))
            """
        )
        df["median_delay_s"] = df["median_delay_s"].astype(float)
        one_route = df["one_route"].astype(bool)
        if group_by_route:
            keep = one_route
        elif route_id:
            keep = one_route & (df["route_id"].astype(str) == str(route_id))
        else:
            keep = ~one_route
        df = df[keep].drop(columns="one_route").reset_index(drop=True)
        return df if group_by_route else df.drop(columns="route_id")
    where, args = "", []
    if route_id:
        where += " and route_id = %s"
        args.append(route_id)
    if stop_id:
        where += " and stop_id = %s"
        args.append(stop_id)
    if direction is not None:
        where += " and direction_id = %s"
        args.append(direction)
    df = q(
        f"""
        select count(*) as n,
               percentile_cont(0.5) within group (order by delay_s) as median_delay_s
        from marts.fct_stop_events
        where status is not null and service_date = {SERVICE_TODAY_SQL} {where}
        """,
        tuple(args),
    )
    df["median_delay_s"] = df["median_delay_s"].astype(float)
    return df


def routes_by_service() -> pd.DataFrame:
    """Every route in today's schedule, busiest first (trips scheduled), with its names."""
    fv = current_fv()
    return q(
        f"""
        select r.route_id, r.route_short_name, r.route_long_name, count(t.trip_id) as trips
        from gtfs.routes r
        left join gtfs.trips t on t.route_id = r.route_id and t.feed_version_id = r.feed_version_id
        where r.feed_version_id = {fv}
        group by 1, 2, 3 order by 4 desc, length(r.route_short_name), r.route_short_name
        """
    )


def route_picker(
    routes: pd.DataFrame,
    key: str,
    all_label: str | None = "All routes",
    query_param: str | None = "route",
    on_change=None,
    args: tuple | None = None,
) -> str | None:
    """A row of route buttons ('All routes' first, then every route by number, all alike);
    returns the chosen route_id, or None for all routes.

    `routes` needs route_id and route_short_name. The choice is kept in the page's address
    (?route=...) so it can be bookmarked and shared. No label: the buttons say what they are.
    on_change, args: called when the visitor chooses, as for any Streamlit control."""
    names = routes.sort_values(
        "route_short_name", key=lambda c: c.astype(str).map(lambda v: (len(v), v))
    )
    ids = names["route_id"].astype(str).tolist()
    label_of = dict(zip(ids, names["route_short_name"].astype(str), strict=False))
    all_key = "__all__"
    options = ([all_key] if all_label else []) + ids
    if key not in st.session_state:
        wanted = st.query_params.get(query_param) if query_param else None
        st.session_state[key] = wanted if wanted in ids else (all_key if all_label else ids[0])
    elif st.session_state[key] not in options:  # e.g. a route with no data in this period
        st.session_state[key] = all_key if all_label else ids[0]
    with st.container(key=f"rp_{key}"):
        choice = st.pills(
            "Route",
            options,
            format_func=lambda r: all_label if r == all_key else label_of.get(r, str(r)),
            key=key,
            required=True,  # clicking the selected button keeps it selected
            label_visibility="collapsed",
            on_change=on_change,
            args=args,
        )
    if choice in ids:
        if query_param:
            address_param(query_param, choice)
        return choice
    if query_param:
        address_param(query_param, None)
    return None if all_label else ids[0]


BUSY_STOPS_SQL = """
    with scored as (
        -- arrivals measured in the last 30 days, all days (precomputed, so this is instant)
        select stop_id, n from marts.mart_lateness
        where period = '30d' and days = 'all' and stop_id is not null
    ),
    named as (
        select s.stop_id, s.stop_code, s.stop_name, sc.n,
               row_number() over (partition by lower(trim(s.stop_name)) order by sc.n desc) as rn
        from scored sc
        join gtfs.stops s on s.stop_id = sc.stop_id and s.feed_version_id = {fv}
        where s.location_type = 0
          -- timing points where buses queue before a station, not places riders wait
          and s.stop_name not ilike '%%arrival zone%%' and s.stop_name not ilike 'approaching %%'
    )
    select stop_id, stop_code, stop_name, n from named where rn = 1 order by n desc limit {n}
"""


def busy_stops(n: int = 9) -> pd.DataFrame:
    """The n busiest well-measured stops (see BUSY_STOPS_SQL); falls back to scheduled visits."""
    fv = current_fv()
    if marts_ready():
        df = q(BUSY_STOPS_SQL.format(fv=fv, n=int(n)))
        if len(df) >= min(n, 3):  # early days: a few well-measured stops beat a full list
            return df
    return q(
        f"""
        with visits as (
            select s.stop_id, s.stop_code, s.stop_name, count(*) as n,
                   row_number() over (partition by lower(trim(s.stop_name)) order by count(*) desc) as rn
            from gtfs.stop_times st
            join gtfs.stops s on s.stop_id = st.stop_id and s.feed_version_id = st.feed_version_id
            where st.feed_version_id = {fv} and s.location_type = 0
              and s.stop_name not ilike '%%arrival zone%%' and s.stop_name not ilike 'approaching %%'
            group by 1, 2, 3
        )
        select stop_id, stop_code, stop_name, n from visits where rn = 1 order by n desc limit {int(n)}
        """
    )


def data_note() -> None:
    """The foot of every page: what the site is, how much data is behind it, how fresh the
    analysis is, and where to go next. Its links to the site's own pages are followed in place
    (static/site.js)."""
    first = collection_start()
    about = (
        "Eugene Bus Watch measures when Lane Transit District's buses actually reach each stop, "
        "from LTD's public schedule and live bus positions. Independent; not affiliated with LTD."
    )
    if first:
        about += f" Collecting since {fmt_date(first)}."
    if first and marts_ready():
        about += " " + build_status()
    st.divider()
    st.html(
        f"<div class='ebw-foot'><p>{html_escape(about)}</p><nav>"
        "<a href='/methods' target='_self'>How it's measured</a>"
        # plain pages with the headline numbers (static_site.py): quick to load and to share
        "<a href='/reports/'>Every route and stop on one page</a>"
        "<a href='https://github.com/blemberger/eugene-bus-reliability' target='_blank' "
        "rel='noopener'>Source code on GitHub</a>"
        f"<a href='mailto:{CONTACT_EMAIL}'>{CONTACT_EMAIL}</a></nav></div>"
    )


def build_status() -> str:
    """'Analysis last rebuilt 4 min ago.' — or a warning if the latest build had errors."""
    b = q("""
        select finished_at, n_errors from analytics.build_log
        where finished_at is not null order by finished_at desc limit 1
    """)
    if b.empty:
        return ""
    ago = fmt_ago(b["finished_at"][0])
    errors = b["n_errors"][0]
    if errors is not None and not pd.isna(errors) and int(errors) > 0:
        return (
            f"The latest analysis build ({ago}) had {int(errors)} error(s); numbers may be stale."
        )
    return f"Analysis last rebuilt {ago}."


def now_local() -> datetime:
    return pd.Timestamp.now(tz=LOCAL_TZ).to_pydatetime()


def local_today() -> date:
    """Today's date in Eugene (the server itself runs on UTC)."""
    return now_local().date()


# ------------------------------------------------------------ next buses at a stop ----
STOP_ROWS_PER_ROUTE = 3  # buses shown per route and direction, coming and just left


def fmt_in(minutes) -> str:
    """Minutes until a bus -> 'now', '7 min', '1 h 05 min'."""
    if minutes is None or pd.isna(minutes):
        return ""
    m = max(0, round(float(minutes)))
    if m == 0:
        return "now"
    return f"{m} min" if m < 60 else f"{m // 60} h {m % 60:02d} min"


def col_clock(label: str, times: pd.Series, help: str | None = None):
    """A time column that adds the weekday when any row is not today in Eugene; wide enough
    for "Wed 12:45 pm"."""
    t = pd.to_datetime(times, utc=True).dt.tz_convert(LOCAL_TZ).dropna()
    other_day = bool((t.dt.date != local_today()).any()) if len(t) else False
    return st.column_config.DatetimeColumn(
        label,
        format="ddd h:mm a" if other_day else "h:mm a",
        timezone=LOCAL_TZ,
        help=help,
        width=120 if other_day else 90,
    )


# narrow route and destination columns in the live tables, so the times fit
COL_ROUTE_NARROW = st.column_config.TextColumn("Route", width=60)
COL_TOWARD_NARROW = st.column_config.TextColumn("Toward", width=150)


JUST_LEFT_MINUTES = 6  # "just left" at a stop: only buses gone this recently


def stop_buses(
    stop_id: str, per_route: int = STOP_ROWS_PER_ROUTE
) -> tuple[pd.DataFrame, pd.DataFrame]:
    """The next `per_route` buses of each route and direction at a stop, however far away in
    time, and the buses that left it in the last JUST_LEFT_MINUTES. Returns (coming, left).

    coming: LTD's live prediction where it has one; beyond the trips LTD is predicting (it
    only predicts trips about to run), the timetable (source = 'timetable'). A stop counts
    as left by the same rule as the Arrivals board: the feed kept reporting it after its
    time, or the bus's next stop was still being updated after it."""
    fv = current_fv()
    sj, sched = schedule_join("p")
    timetable = ""
    last = "coalesce(se.is_last_stop, false)" if marts_ready() else "false"
    if marts_ready():
        timetable = """
            union all
            select se.trip_id, se.service_date, se.stop_sequence, se.scheduled_arrival as t,
                   se.scheduled_arrival as scheduled, 'timetable' as source
            from intermediate.int_scheduled_stop_events se
            where se.stop_id = %(stop)s
              and se.scheduled_arrival between now() and now() + interval '36 hours'
              and not se.is_last_stop
              and not exists (
                  select 1 from rt.prediction_current x
                  where x.trip_id = se.trip_id and x.start_date = se.service_date
                    and x.stop_sequence = se.stop_sequence)"""
    df = q_fresh(
        f"""
        with pred as (
            select p.trip_id, p.start_date as service_date, p.stop_sequence,
                   coalesce(p.arrival_time, p.departure_time) as t, {sched} as scheduled,
                   p.last_seen_at, nx.next_seen, {last} as is_last
            from rt.prediction_current p
            left join lateral (
                select x.last_seen_at as next_seen from rt.prediction_current x
                where x.trip_id = p.trip_id and x.start_date = p.start_date
                  and x.stop_sequence > p.stop_sequence
                order by x.stop_sequence limit 1
            ) nx on true
            {sj}
            where p.stop_id = %(stop)s and coalesce(p.arrival_time, p.departure_time) is not null
        ),
        classed as (
            select *, t < now() and (last_seen_at >= t + interval '20 seconds'
                                     or next_seen >= t + interval '20 seconds') as departed
            from pred
            where not is_last  -- a bus ending its trip here is not one to catch
        ),
        events as (
            select trip_id, service_date, stop_sequence, t, scheduled, 'left' as source
            from classed where departed and t >= now() - interval '{JUST_LEFT_MINUTES} minutes'
            union all
            select trip_id, service_date, stop_sequence, t, scheduled, 'live'
            from classed
            where not departed and last_seen_at > now() - interval '3 minutes'
              and t >= now() - interval '2 minutes'
            {timetable}
        ),
        ranked as (
            select e.*, tr.route_id, tr.direction_id, tr.trip_headsign as headsign,
                   r.route_short_name as route,
                   coalesce(stt.timepoint, case when stt.arrival_seconds is null then 0 else 1 end) = 1
                       as is_timepoint,
                   extract(epoch from e.t - e.scheduled)::int as delay_s,
                   row_number() over (
                       partition by tr.route_id, tr.direction_id, e.source = 'left'
                       order by case when e.source = 'left' then -extract(epoch from e.t)
                                     else extract(epoch from e.t) end
                   ) as n
            from events e
            join gtfs.trips tr on tr.trip_id = e.trip_id and tr.feed_version_id = {fv}
            join gtfs.routes r on r.route_id = tr.route_id and r.feed_version_id = {fv}
            left join gtfs.stop_times stt on stt.feed_version_id = {fv} and stt.trip_id = e.trip_id
                                         and stt.stop_sequence = e.stop_sequence
        )
        select * from ranked where n <= %(n)s order by t
        """,
        {"stop": stop_id, "n": per_route},
        marker=live_marker()["fid"],
    )
    df["t"] = pd.to_datetime(df["t"], utc=True)
    coming = df[df["source"] != "left"].copy()
    left = df[df["source"] == "left"].sort_values("t", ascending=False).copy()
    now = data_now()
    coming["mins"] = ((coming["t"] - now).dt.total_seconds() / 60).clip(lower=0)
    live = coming["source"] == "live"
    coming = add_honest_columns(
        coming.assign(m=coming["mins"].where(live)), "m", "route_id", "is_timepoint"
    )
    coming.loc[~live, "delay_s"] = None  # a timetable row has no prediction to be late by
    return coming, left


def show_coming(coming: pd.DataFrame, empty: str) -> None:
    """The 'coming up' table of stop_buses()."""
    if coming.empty:
        st.caption(empty_message(empty))
        return
    table(
        pd.DataFrame(
            {
                "Route": coming["route"],
                "Toward": clean_headsigns(coming),
                "Arrives": local_times(coming["t"]),
                "In": coming["mins"].map(fmt_in),
                # text, so a timetable row shows blank rather than "None"
                "Likely in": [
                    "" if v is None or pd.isna(v) else f"{float(v):.0f} min"
                    for v in coming["likely_min"]
                ],
                "8 in 10 buses": coming["usual_range"],
                "Scheduled": local_times(coming["scheduled"]),
                "Min late": [
                    "" if v is None or pd.isna(v) else f"{float(v):.1f}"
                    for v in late_minutes(coming["delay_s"])
                ],
                "Time from": coming["source"].map(
                    {"live": "LTD prediction", "timetable": "timetable only"}
                ),
            }
        ),
        hide_index=True,
        width="stretch",
        column_config={
            "Route": COL_ROUTE_NARROW,
            "Toward": COL_TOWARD_NARROW,
            "Arrives": col_clock("Arrives", coming["t"]),
            "In": st.column_config.TextColumn(
                "In",
                help="Time until LTD's predicted time, or the timetable's where LTD has no prediction yet.",
            ),
            "Likely in": st.column_config.TextColumn("Likely in", help=col_likely()["help"]),
            "8 in 10 buses": col_usual(),
            "Scheduled": col_clock("Scheduled", coming["scheduled"]),
            "Min late": st.column_config.TextColumn(
                "Min late",
                help="How late LTD's prediction puts the bus, in minutes; negative = early.",
            ),
            "Time from": st.column_config.TextColumn(
                "Time from",
                help="LTD only predicts trips that are about to run; later buses show the timetable.",
            ),
        },
    )


def show_left(left: pd.DataFrame, empty: str) -> None:
    """The 'just left' table of stop_buses()."""
    if left.empty:
        st.caption(empty)
        return
    table(
        pd.DataFrame(
            {
                "Route": left["route"],
                "Toward": clean_headsigns(left),
                "Left at": local_times(left["t"]),
                "Scheduled": local_times(left["scheduled"]),
                "Min late": late_minutes(left["delay_s"]),
                "Ago": local_times(left["t"]),
            }
        ),
        hide_index=True,
        width="stretch",
        column_config={
            "Route": COL_ROUTE_NARROW,
            "Toward": COL_TOWARD_NARROW,
            "Left at": col_clock("Left at", left["t"]),
            "Scheduled": col_clock("Scheduled", left["scheduled"]),
            "Min late": col_late(),
            "Ago": col_ago(),
        },
    )


# ------------------------------------------------------------ the timetable itself ----
# Plain schedule information, for reference beside the reliability numbers: which buses are
# due at a stop, hour by hour, and a route's timetable at its timepoints, as LTD publishes them.
TIMETABLE_DAYS = {"weekday": "Weekdays", "saturday": "Saturdays", "sunday": "Sundays"}


def timetable_services() -> dict[str, tuple[date | None, list[str]]]:
    """For weekdays, Saturdays and Sundays: a date in the next two weeks that stands for them
    (for weekdays, the one with the most service; a holiday has less) and the schedule's
    service ids that run that day. The timetable in force today, with its exceptions."""
    fv = current_fv()
    df = q(
        f"""
        with d as (
            select g::date as day
            from generate_series(((now() at time zone '{LOCAL_TZ}') - interval '3 hours')::date,
                                 ((now() at time zone '{LOCAL_TZ}') - interval '3 hours')::date + 13,
                                 interval '1 day') g
        ),
        runs as (
            select d.day, c.service_id
            from d join gtfs.calendar c
              on c.feed_version_id = {fv} and d.day between c.start_date and c.end_date
             and case extract(isodow from d.day)::int
                   when 1 then c.monday when 2 then c.tuesday when 3 then c.wednesday
                   when 4 then c.thursday when 5 then c.friday when 6 then c.saturday
                   else c.sunday end
            where not exists (
                select 1 from gtfs.calendar_dates x
                where x.feed_version_id = {fv} and x.service_id = c.service_id
                  and x.date = d.day and x.exception_type = 2)
            union
            select x.date, x.service_id from gtfs.calendar_dates x join d on d.day = x.date
            where x.feed_version_id = {fv} and x.exception_type = 1
        )
        select d.day, extract(isodow from d.day)::int as dow,
               array_remove(array_agg(r.service_id), null) as ids,
               (select count(*) from gtfs.trips t
                where t.feed_version_id = {fv} and t.service_id = any(array_agg(r.service_id)))
                   as trips
        from d left join runs r using (day)
        group by 1, 2 order by 1
        """
    )
    out: dict[str, tuple[date | None, list[str]]] = {}
    for kind, dows in (("weekday", range(1, 6)), ("saturday", (6,)), ("sunday", (7,))):
        rows = df[df["dow"].isin(list(dows))]
        if kind == "weekday":
            rows = rows.sort_values(["trips", "day"], ascending=[False, True])
        pick = rows.iloc[0] if len(rows) else None
        out[kind] = (pick["day"], list(pick["ids"] or [])) if pick is not None else (None, [])
    return out


def timetable_day_picker(key: str) -> str:
    """Weekdays / Saturdays / Sundays, starting on today's."""
    today = {6: "saturday", 7: "sunday"}.get(service_today().isoweekday(), "weekday")
    choice = st.segmented_control(
        "Days",
        list(TIMETABLE_DAYS),
        format_func=lambda k: TIMETABLE_DAYS[k],
        default=today,
        key=key,
    )
    return choice or today


def clock(seconds) -> str:
    """Seconds after the service day's start -> '6:05 am' (after-midnight trips: '12:20 am')."""
    s = int(seconds)
    return dtime(s // 3600 % 24, s // 60 % 60).strftime("%I:%M %p").lstrip("0").lower()


def stop_timetable(stop_id: str, day: str) -> pd.DataFrame:
    """The buses due at a stop on a day of `day`'s kind, hour by hour: one row per hour, one
    column per route and direction ('11 → Thurston'), the times each is due in that hour in
    each cell ('6:06  6:21  6:36'; the hour's am/pm is in the row's first column). Buses that
    only drop off here are left out.
    LTD's schedule gives times only at timepoints; at the stops between, the time is the one
    worked out from the timepoints either side (int_stop_times_filled, as trip planners do),
    and the result's attrs["estimated"] says the stop has such times."""
    fv = current_fv()
    _, ids = timetable_services()[day]
    if not ids:
        return pd.DataFrame()
    df = q(
        f"""
        with trip_stops as (
            select f.trip_id, f.stop_sequence, f.stop_id, f.arrival_seconds, f.has_scheduled_time,
                   max(f.stop_sequence) over (partition by f.trip_id) as last_sequence
            from intermediate.int_stop_times_filled f
            join gtfs.trips t on t.trip_id = f.trip_id and t.feed_version_id = f.feed_version_id
            where f.feed_version_id = {fv} and t.service_id = any(%s)
              and f.trip_id in (select x.trip_id from gtfs.stop_times x
                                where x.feed_version_id = {fv} and x.stop_id = %s)
        )
        select r.route_short_name as route, t.direction_id, t.trip_headsign as headsign,
               coalesce(st.departure_seconds, ts.arrival_seconds) as s,
               not ts.has_scheduled_time as estimated
        from trip_stops ts
        join gtfs.stop_times st on st.feed_version_id = {fv} and st.trip_id = ts.trip_id
         and st.stop_sequence = ts.stop_sequence
        join gtfs.trips t on t.trip_id = ts.trip_id and t.feed_version_id = {fv}
        join gtfs.routes r on r.route_id = t.route_id and r.feed_version_id = {fv}
        where ts.stop_id = %s and ts.arrival_seconds is not null
          and coalesce(st.pickup_type, 0) <> 1
          -- not the end of the trip: nobody boards there
          and ts.stop_sequence < ts.last_sequence
        """,
        (ids, stop_id, stop_id),
    )
    if df.empty:
        return df
    estimated = bool(df["estimated"].any())
    df["toward"] = clean_headsigns(df)
    df["col"] = [
        f"{r} → {h}" if h else str(r) for r, h in zip(df["route"], df["toward"], strict=False)
    ]
    df["hour"] = (df["s"].astype(int) // 3600).astype(int)  # 24+ = after midnight
    df["minute"] = (df["s"].astype(int) // 60 % 60).astype(int)
    df["time"] = [
        f"{(h % 12) or 12}:{m:02d}" for h, m in zip(df["hour"], df["minute"], strict=False)
    ]
    cols = sorted(
        df["col"].unique(),
        key=lambda c: (len(c.split(" ")[0]), c.split(" ")[0], c),
    )
    hours = sorted(df["hour"].unique())
    table_rows = []
    for h in hours:
        row = {"Hour": hour_label(h)}
        for c in cols:
            here = df[(df["hour"] == h) & (df["col"] == c)].sort_values("minute")
            row[c] = "\u2002".join(here["time"])  # an en space between times
        table_rows.append(row)
    out = pd.DataFrame(table_rows, columns=["Hour", *cols])
    out.attrs["estimated"] = estimated
    return out


def route_timetable(route_id: str, direction: int, day: str) -> pd.DataFrame:
    """A route's timetable in one direction on a day of `day`'s kind, as LTD prints it: one row
    per trip, one column per timepoint (numbered as on the route's report card), in the order
    the bus reaches them; blank where a trip doesn't serve that timepoint."""
    fv = current_fv()
    _, ids = timetable_services()[day]
    if not ids:
        return pd.DataFrame()
    df = q(
        f"""
        select st.trip_id, st.stop_id::text as stop_id, st.stop_sequence, s.stop_name,
               coalesce(st.departure_seconds, st.arrival_seconds) as sec
        from gtfs.stop_times st
        join gtfs.trips t on t.trip_id = st.trip_id and t.feed_version_id = st.feed_version_id
        join gtfs.stops s on s.stop_id = st.stop_id and s.feed_version_id = st.feed_version_id
        where st.feed_version_id = {fv} and t.route_id = %s and t.direction_id = %s
          and t.service_id = any(%s) and coalesce(st.timepoint, 1) = 1
          and coalesce(st.departure_seconds, st.arrival_seconds) is not null
        """,
        (str(route_id), int(direction), ids),
    )
    if df.empty:
        return df
    _, place_of = route_order(str(route_id), int(direction), fv)
    df["place"] = [
        place_of.get((str(s), int(q_)))
        for s, q_ in zip(df["stop_id"], df["stop_sequence"], strict=False)
    ]
    df = df.dropna(subset=["place"])
    df["place"] = df["place"].astype(int)
    names = (
        df.groupby("place")["stop_name"].first().sort_index()
    )  # one name per timepoint, in route order
    cols = {p: f"{p + 1}. {n}" for p, n in names.items()}
    first = df.groupby("trip_id")["sec"].min().sort_values()
    rows = []
    for trip in first.index:
        t = df[df["trip_id"] == trip].sort_values("sec")
        row = {cols[p]: "" for p in names.index}
        for p, sec in zip(t["place"], t["sec"], strict=False):
            row[cols[p]] = clock(sec)
        rows.append(row)
    return pd.DataFrame(rows, columns=list(cols.values()))


@section
def timetable_card(title: str, key: str, build, note: str = "") -> None:
    """A folded section with the plain timetable (build(day) -> DataFrame), the days to show
    chosen inside it; `note` says how to read it. The timetable is fetched and drawn only when
    the section is opened (a page view that never opens it doesn't pay for it). Above the
    table, the days it is for (static/site.css styles the st-key-ttcard_ container)."""
    with card(f"tt_{key}"), st.container(key=f"ttcard_{key}"):
        fold = st.expander(title, key=f"ttopen_{key}", on_change="rerun")
        if not fold.open:
            return
    with fold:
        day = timetable_day_picker(key)
        with loading(f"tt_{key}", 660):
            when, _ = timetable_services()[day]
            tt = build(day)
            st.markdown(
                f"<div class='ebw-ttday'>{TIMETABLE_DAYS[day]}"
                + (f"<span>the schedule for {when:%a}, {fmt_date(when)}</span>" if when else "")
                + "</div>",
                unsafe_allow_html=True,
            )
            if tt.empty:
                st.caption(f"No buses scheduled here on {TIMETABLE_DAYS[day]}.")
                return
            link_table(
                tt.to_dict("records"),
                [
                    {
                        "key": c,
                        "label": c,
                        # as wide as the longest heading or times, so nothing runs into the next
                        # column; on a phone the table scrolls sideways
                        "width": "minmax(max-content, 1fr)",
                        "bold": i == 0,
                        "sort": None,  # a timetable reads in its own order
                    }
                    for i, c in enumerate(tt.columns)
                ],
                max_height=560,
                key=f"tt{key}",
            )
            estimated = (
                " LTD's schedule fixes times only at timepoints; the times here are worked out "
                "from the timepoints either side, as trip planners do."
                if tt.attrs.get("estimated")
                else ""
            )
            st.caption(
                (note + " " if note else "")
                + f"From LTD's published schedule; holidays and detours can change it.{estimated}"
            )


# ---------------------------------------- the predictions on show now, as they changed ----
# Every value LTD's prediction for a trip at a stop has held (history and current), to join
# to the trip-stops a chart follows.
_PREDICTION_VALUES = """
    select trip_id, start_date, stop_sequence, arrival_time, departure_time,
           first_seen_at, last_seen_at
    from rt.prediction_history
    union all
    select trip_id, start_date, stop_sequence, arrival_time, departure_time,
           first_seen_at, last_seen_at
    from rt.prediction_current
"""

# the buses due at one stop in the next 45 minutes, every prediction value each has held there,
# with its timetable time there ({fv}: the schedule version in force)
COMING_SQL = (
    """
    with coming as (
        select trip_id, start_date, stop_sequence from rt.prediction_current
        where stop_id = %s
          and coalesce(arrival_time, departure_time)
              between now() - interval '2 minutes' and now() + interval '45 minutes'
          and last_seen_at > now() - interval '3 minutes'
    )
    select u.trip_id, r.route_short_name as route, t.trip_headsign as headsign,
           u.first_seen_at, u.last_seen_at,
           coalesce(u.arrival_time, u.departure_time) as predicted,
           se.scheduled_arrival as scheduled
    from ("""
    + _PREDICTION_VALUES
    + """) u
    join coming c using (trip_id, start_date, stop_sequence)
    join gtfs.trips t  on t.trip_id = u.trip_id and t.feed_version_id = {fv}
    join gtfs.routes r on r.route_id = t.route_id and r.feed_version_id = {fv}
    left join intermediate.int_scheduled_stop_events se
      on se.service_date = c.start_date and se.trip_id = c.trip_id
     and se.stop_sequence = c.stop_sequence
    where coalesce(u.arrival_time, u.departure_time) is not null
    order by u.trip_id, u.first_seen_at
    """
)

# the buses on one route now (in one direction, {direction}), every prediction value each has
# held for the end of its trip, with its timetable times at the start and the end: trips whose
# scheduled start has come (or comes within 5 minutes) and whose end is not yet past
ROUTE_NOW_SQL = (
    """
    with live as (
        select p.trip_id, p.start_date, p.stop_sequence, p.stop_id
        from rt.prediction_current p
        join gtfs.trips t on t.trip_id = p.trip_id and t.feed_version_id = {fv}
        join intermediate.int_scheduled_stop_events se
          on se.service_date = p.start_date and se.trip_id = p.trip_id
         and se.stop_sequence = p.stop_sequence and se.is_last_stop
        where t.route_id = %s {direction}
          and p.last_seen_at > now() - interval '3 minutes'
          and coalesce(p.arrival_time, p.departure_time) > now() - interval '2 minutes'
    )
    select u.trip_id, t.trip_headsign as headsign, r.route_short_name as route,
           s.stop_name as last_stop, u.first_seen_at, u.last_seen_at,
           coalesce(u.arrival_time, u.departure_time) as predicted,
           se.scheduled_arrival as scheduled, sf.scheduled_arrival as starts
    from ("""
    + _PREDICTION_VALUES
    + """) u
    join live c using (trip_id, start_date, stop_sequence)
    join gtfs.trips t  on t.trip_id = u.trip_id and t.feed_version_id = {fv}
    join gtfs.routes r on r.route_id = t.route_id and r.feed_version_id = {fv}
    join gtfs.stops s  on s.stop_id = c.stop_id and s.feed_version_id = {fv}
    join intermediate.int_scheduled_stop_events se
      on se.service_date = c.start_date and se.trip_id = c.trip_id
     and se.stop_sequence = c.stop_sequence
    join intermediate.int_scheduled_stop_events sf
      on sf.service_date = c.start_date and sf.trip_id = c.trip_id and sf.is_first_stop
    where coalesce(u.arrival_time, u.departure_time) is not null
      and sf.scheduled_arrival <= now() + interval '5 minutes'
    order by u.trip_id, u.first_seen_at
    """
)


def _local(s) -> pd.Series:
    """UTC timestamps -> Eugene clock times without a zone, as the charts' time axes take them."""
    return pd.to_datetime(pd.Series(s), utc=True).dt.tz_convert(LOCAL_TZ).dt.tz_localize(None)


def _hm(t) -> str:
    """'10:15 am', to the nearest minute (10:15:40 reads 10:16), as apps show predictions."""
    t = pd.Timestamp(t).round("min")
    return t.strftime("%I:%M %p").lstrip("0").lower()


def _hms(t) -> str:
    """'10:15:40 am': LTD's predictions are to the second; shown so in the hover text, so the
    time and the minutes late beside it agree exactly."""
    return pd.Timestamp(t).strftime("%I:%M:%S %p").lstrip("0").lower()


PREDICTION_MARKER = 13  # a dot where LTD's prediction changed: big enough to aim at


def lateness_now_chart(hist: pd.DataFrame, label_of, hover_of, place: str, y_title: str):
    """Buses on their way, one line each: how late LTD's prediction put the bus against the
    timetable (up; on time is the dashed line) at each moment (across), stepping where the
    prediction changed (a dot) and running on to when LTD last said it. Measured from on time
    rather than drawn as clock times, so a few buses due far apart still show small changes.
    hist: one row per prediction value (trip_id, first_seen_at, last_seen_at, predicted,
    scheduled, and what label_of / hover_of read); label_of(row) names a bus in the legend,
    hover_of(row) heads its hover text; place: where the prediction is for ('here', 'at
    Thurston Station')."""
    hist = hist[hist["scheduled"].notna()].copy()
    hist["late_s"] = (
        pd.to_datetime(hist["predicted"], utc=True) - pd.to_datetime(hist["scheduled"], utc=True)
    ).dt.total_seconds()
    first = hist.sort_values("first_seen_at").groupby("trip_id", sort=False).first()
    order = first.sort_values("scheduled").index
    palette = [BRAND, *LINE_COLOURS]
    fig = go.Figure()
    on_time_line(fig)
    xs: list = []
    ys: list = []
    for i, trip in enumerate(order):
        colour = palette[i % len(palette)]
        g = hist[hist["trip_id"] == trip].sort_values("first_seen_at")
        row = first.loc[trip]
        name, head = label_of(row), hover_of(row)
        said = list(_local(g["first_seen_at"]))
        pred = list(_local(g["predicted"]))
        late = [v / 60 for v in g["late_s"].astype(float)]
        x = [*said, _local(g["last_seen_at"]).iloc[-1]]
        y = [*late, late[-1]]
        fig.add_trace(
            go.Scatter(
                x=x,
                y=y,
                mode="lines+markers",
                name=name,
                line={"color": colour, "width": LINE_MAIN, "shape": "hv"},
                marker={"size": [PREDICTION_MARKER] * len(said) + [0], "color": colour},
                hovertext=[
                    f"<b>{head}</b><br>At {_hm(a)}, LTD predicted {_hms(p)} {place}:"
                    f"<br>{fmt_delay(m * 60)}"
                    for a, p, m in zip(said, pred, late, strict=False)
                ]
                + [
                    f"<b>{head}</b><br>Still predicted {_hms(pred[-1])} {place}:"
                    f"<br>{fmt_delay(late[-1] * 60)}"
                ],
                hoverinfo="text",
            )
        )
        xs += x
        ys += y
    if not xs:
        return None
    lo, hi = min(xs), max(xs)
    if hi - lo < pd.Timedelta(minutes=5):
        lo = hi - pd.Timedelta(minutes=5)
    pad = (hi - lo) * 0.03
    fig.update_layout(
        xaxis={
            "title": "When LTD predicted it",
            "range": [lo - pad, hi + pad],
            "tickformat": "%-I:%M",
        },
        yaxis=minutes_axis(ys, pad=0.4) | {"title": y_title},
        # named even when there is one bus, so its name is there without hovering
        showlegend=True,
        legend={"orientation": "h", "yanchor": "bottom", "y": 1.02, "x": 0, "xanchor": "left"},
        hovermode="closest",
        height=420,
    )
    return fig


def coming_now_chart(hist: pd.DataFrame) -> None:
    """The buses coming to one stop now (lateness_now_chart), then a table of the same. hist:
    one row per prediction value (trip_id, route, headsign, first_seen_at, last_seen_at,
    predicted, scheduled)."""
    hist = hist.copy()
    hist["toward"] = clean_headsigns(hist)

    def due(r) -> str:
        return _hm(_local([r["scheduled"]])[0])

    fig = lateness_now_chart(
        hist,
        lambda r: f"Route {r['route']}, due {due(r)}",
        lambda r: (
            f"Route {r['route']}"
            + (f" to {r['toward']}" if r["toward"] else "")
            + f", due here {due(r)}"
        ),
        "here",
        "Predicted, against the timetable",
    )
    if fig is None:
        st.info("None of the buses coming here has a time in the timetable to compare with.")
        return
    show_chart(fig)
    last = hist.sort_values("first_seen_at").groupby("trip_id").last().sort_values("scheduled")
    changes = hist.groupby("trip_id").size() - 1
    rows = pd.DataFrame(
        {
            "Route": last["route"].astype(str).to_numpy(),
            "Toward": last["toward"].to_numpy(),
            "Timetable": local_times(last["scheduled"]).to_numpy(),
            "Now predicted": local_times(last["predicted"]).to_numpy(),
            "Changes": changes.reindex(last.index).to_numpy(),
        }
    )
    if is_mobile():  # what fits a phone's width
        rows = rows.drop(columns=["Toward"])
    table(
        rows,
        hide_index=True,
        width="stretch",
        column_config={
            "Timetable": col_time("Timetable"),
            "Now predicted": col_time("Now predicted"),
            "Changes": col_count(
                "Changes", help="How many times LTD has changed this bus's prediction here."
            ),
        },
    )


@live(every=POLL_SECONDS)
def _coming_now_live(stop_id: str) -> None:
    """The chart and table for one stop, redrawn with each update of LTD's feed. A failure is
    said in the card, not left as an empty space."""
    try:
        hist = q_live(COMING_SQL.format(fv=current_fv()), (stop_id,))
        if hist.empty:
            st.info("No buses predicted for this stop in the next 45 minutes.")
        else:
            coming_now_chart(hist)
    except Exception as exc:  # noqa: BLE001
        st.error(f"This chart couldn't be drawn: {type(exc).__name__}: {exc}")


COMING_NOW_HELP = (
    "Each line is a bus on its way here, named by its time in the timetable. Up: how late "
    "LTD's prediction for it was against that time (the dashed line is on time). Across: when "
    "LTD made that prediction. A dot is where the prediction changed; a line climbing means "
    "the bus is falling behind."
)


def coming_now_card(stop_id: str | None, stop_name: str | None, picker=None) -> None:
    """'Predictions for the buses coming to … now', in its own card. picker, if given, draws a
    stop choice under the title (the Predictions page repeats its stop list there); with no
    stop chosen, the card says to choose one."""
    with card():
        st.subheader(
            f"Predictions for the buses coming to {stop_name} now"
            if stop_id
            else "Predictions for the buses coming to a stop now",
            anchor="coming",
            help=COMING_NOW_HELP,
        )
        if picker is not None:
            picker()
        if not stop_id:
            st.info(
                "Choose a stop to see the buses coming to it and how LTD's predictions for "
                "them have changed."
            )
            return
        _coming_now_live(stop_id)


@live(every=POLL_SECONDS)
def _route_now_live(route_id: str, direction: int | None) -> None:
    try:
        hist = q_live(
            ROUTE_NOW_SQL.format(
                fv=current_fv(),
                direction="" if direction is None else "and t.direction_id = %s",
            ),
            (route_id, *(() if direction is None else (int(direction),))),
        )
        if hist.empty:
            st.info("No buses on this route right now.")
            return
        hist = hist.copy()
        hist["toward"] = clean_headsigns(hist)
        hist["end"] = [clean_stop_name(v) for v in hist["last_stop"]]

        def due(r) -> str:
            return _hm(_local([r["scheduled"]])[0])

        def where(r) -> str:
            return r["toward"] or r["end"]

        fig = lateness_now_chart(
            hist,
            lambda r: f"Due at {where(r)} {due(r)}",
            lambda r: f"Bus due at {r['end']} at {due(r)}",
            "there",
            "Predicted at the end of the line",
        )
        if fig is None:
            st.info("No buses on this route right now.")
        else:
            show_chart(fig)
    except Exception as exc:  # noqa: BLE001
        st.error(f"This chart couldn't be drawn: {type(exc).__name__}: {exc}")


def route_now_card(route_id: str, route_name: str, direction: int | None) -> None:
    """'How late the buses on route … are running now', in its own card."""
    with card():
        st.subheader(
            f"How late the buses on route {route_name} are running now",
            help="Each line is a bus on the route now (in the direction chosen above), named by "
            "the time the timetable has it reach the end of the line. Up: how late LTD's "
            "prediction puts it there against that time (the dashed line is on time). Across: "
            "when LTD made that prediction. A line climbing means the bus is falling behind.",
        )
        _route_now_live(route_id, direction)
