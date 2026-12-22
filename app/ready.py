"""Keeps the main pages ready.

A page's numbers come out of the database, and a result is kept in memory only while someone
has asked for it in the last 24 hours (common.q); after a restart nothing is recomputed until
the first visitor arrives. On a site with few visitors, the one who waits for the database is
often the only one that day: 1.5 s and more for the Overview, where kept results take 0.6 s.
So the site asks itself. When it starts, and every six hours after, keep_ready() draws each
main page with its default choices over a connection to its own server, exactly as a browser
would. The results are then always in use, so common.refresh_queries() brings them up to date
after every update and they are there before the first visitor; that refresher does the
keeping, a pass only has to count as a visitor a few times a day. A pass takes the server's
one processor for up to 20 s, so it stays clear of the updates of the analysis: it waits for
a running one to finish, and then a few minutes more. (It used to run every quarter of an
hour, at first beside the updates, then straight after each: the moment `make deploy` says
READY and a visitor's page gets its newest numbers.)

A pass is also a check of those pages on the real data: a page that draws an error box where
a section should be counts as failed, and the pass's line in the log names it (`make deploy`
ends with that line; `make fetch-dump` shows the latest).

Started by serve.py, in a thread beside Streamlit. Its visits carry the cookie that keeps a
browser out of the visitor counts (common.not_counted), and a browser name of their own.
"""

from __future__ import annotations

import os
import time

import psycopg
from streamlit.proto.BackMsg_pb2 import BackMsg
from streamlit.proto.ForwardMsg_pb2 import ForwardMsg
from websockets.sync.client import connect

from eugene_bus_reliability.analytics import NOT_COUNTED_COOKIE

# The pages in the menu, by the last part of their address (the Overview has none). A stop's
# or a route's own page is not among them: each would add its queries to every update's work.
PAGES = ("", "routes", "stops", "accuracy", "map", "arrivals", "methods")
EVERY_S = 6 * 3600
AGENT = "EugeneBusWatch-keep-ready"
# how long a pass waits for a running update to finish (they take 3 to 7 minutes), and how
# often it looks
WAIT_FOR_UPDATE_S = 10 * 60
LOOK_EVERY_S = 15
# after an update has finished, the kept results are brought up to date (under half a minute)
# and people look at the new numbers; the next update is a quarter of an hour after the last
AFTER_UPDATE_S = 4 * 60


def update_running() -> bool:
    """Is an update of the analysis running now? The scheduler writes a row to
    analytics.build_log when one starts and fills in its end when it finishes; a start from
    over half an hour ago without an end is an update that was cut off. False when the
    database can't be asked."""
    try:
        with psycopg.connect(os.environ["DATABASE_URL"], connect_timeout=5) as conn:
            row = conn.execute(
                "select count(*) from analytics.build_log "
                "where finished_at is null and started_at > now() - interval '30 minutes'"
            ).fetchone()
        return bool(row and row[0])
    except Exception:  # noqa: BLE001
        return False


def wait_for_update() -> float:
    """Wait while an update is running (at most WAIT_FOR_UPDATE_S) and, if one was, for
    AFTER_UPDATE_S after it; return the seconds waited."""
    t0 = time.monotonic()
    while update_running() and time.monotonic() - t0 < WAIT_FOR_UPDATE_S:
        time.sleep(LOOK_EVERY_S)
    if time.monotonic() - t0 > 1:
        time.sleep(AFTER_UPDATE_S)
    return time.monotonic() - t0


def draw(page: str, port: int, timeout: float = 180.0) -> float:
    """Draw one page as a browser would; return how long the server took, in seconds. The
    server says when the page's script and all its sections have finished. An error box among
    what it drew (a section that failed) is an error here too."""
    boxes: list[str] = []
    done = ForwardMsg.ScriptFinishedStatus
    ask = BackMsg()
    ask.rerun_script.page_name = page
    ask.rerun_script.query_string = ""
    t0 = time.monotonic()
    with connect(
        f"ws://127.0.0.1:{port}/_stcore/stream",
        subprotocols=["streamlit"],
        additional_headers={"User-Agent": AGENT, "Cookie": f"{NOT_COUNTED_COOKIE}=1"},
        max_size=None,
        open_timeout=10,
    ) as server:
        server.send(ask.SerializeToString())
        while True:
            left = timeout - (time.monotonic() - t0)
            if left <= 0:
                raise TimeoutError(f"{page or 'overview'} not drawn in {timeout:.0f} s")
            answer = ForwardMsg()
            answer.ParseFromString(server.recv(timeout=left))
            kind = answer.WhichOneof("type")
            if kind == "delta" and answer.delta.WhichOneof("type") == "new_element":
                element = answer.delta.new_element
                if element.WhichOneof("type") == "exception" and not element.exception.is_warning:
                    boxes.append(f"{element.exception.type}: {element.exception.message}"[:100])
            if kind != "script_finished":
                continue
            if answer.script_finished == done.FINISHED_SUCCESSFULLY:
                if boxes:
                    raise RuntimeError(f"drew {len(boxes)} error box(es), the first: {boxes[0]}")
                return time.monotonic() - t0
            if answer.script_finished == done.FINISHED_WITH_COMPILE_ERROR:
                raise RuntimeError(f"{page or 'overview'}: the page's script does not compile")
            # otherwise the script started over, or one section finished: keep listening


def one_pass(port: int) -> tuple[dict[str, float], dict[str, str]]:
    """Draw every page once: seconds taken per page, and the error for each that failed."""
    took: dict[str, float] = {}
    failed: dict[str, str] = {}
    for page in PAGES:
        name = page or "overview"
        try:
            took[name] = draw(page, port)
        except Exception as exc:  # noqa: BLE001 — a page that fails must not stop the others
            failed[name] = f"{type(exc).__name__}: {exc}".strip(": ")[:160]
    return took, failed


def keep_ready(port: int = 8501) -> None:
    """Forever: draw the main pages, then wait EVERY_S, and for a running update to be over
    (the first pass doesn't wait: the site has just started and has nothing ready). One line
    in the log per pass, naming any page that failed."""
    first = True
    while True:
        waited = 0.0 if first else wait_for_update()
        try:
            took, failed = one_pass(port)
        except Exception as exc:  # noqa: BLE001 — never let the thread end
            took, failed = {}, {"all": f"{type(exc).__name__}: {exc}"[:120]}
        if first and not took:  # the server isn't listening yet
            time.sleep(1)
            continue
        total = sum(took.values())
        slowest = max(took, key=took.get) if took else None
        print(
            f"keep-ready: {len(took)} main pages drawn in {total:.1f} s"
            + (" since the site started" if first else "")
            + (f" (slowest: {slowest} {took[slowest]:.1f} s)" if slowest else "")
            + (f", after waiting {waited:.0f} s for an update to be over" if waited > 1 else "")
            + (f"; FAILED: {failed}" if failed else "; no error box on any"),
            flush=True,
        )
        first = False
        time.sleep(EVERY_S)
