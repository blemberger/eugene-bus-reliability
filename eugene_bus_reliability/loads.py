"""How long visits took to load, step by step, as the web server and the site recorded them.

A browser that has never been here fetches the site's files, runs them, connects to the site,
and only then asks for its page; the page's charts need a large file of their own. Caddy's
access log has when each of those requests started and ended, and site.page_view has how long
the server took to draw the page. Put together per visit, they show where a slow first visit
spent its time. `make server-dump` pipes the newest part of the access log into `loads`.
"""

from __future__ import annotations

import json
from collections import defaultdict
from datetime import UTC, datetime, timedelta
from typing import TextIO
from urllib.parse import urlsplit

import psycopg

from eugene_bus_reliability.visitors import BOTS, LOCAL_TZ, NOT_A_PAGE

# what belongs to one visit: requests from the same browser this long after it asked for a page
VISIT_S = 45
# a browser that fetched at least this many of the site's files had none of them saved
FIRST_VISIT_FILES = 40
SHOWN = 20


def requests(stream: TextIO, bots: bool = False) -> dict[tuple, list[dict]]:
    """The log's requests per browser (address and browser name), each with its path and when
    it started and ended. People only, unless bots is set."""
    by_browser: dict[tuple, list[dict]] = defaultdict(list)
    for line in stream:
        try:
            entry = json.loads(line)
            request = entry["request"]
            end = float(entry["ts"])
            start = end - float(entry.get("duration") or 0)
        except (ValueError, KeyError, TypeError):
            continue
        ua = ((request.get("headers") or {}).get("User-Agent") or [""])[0]
        if request.get("method") != "GET" or not ua or (BOTS.search(ua) and not bots):
            continue
        by_browser[(request.get("client_ip") or request.get("remote_ip"), ua)].append(
            {
                "path": urlsplit(request.get("uri", "")).path or "/",
                "start": start,
                "end": end,
                "status": entry.get("status"),
                "size": int(entry.get("size") or 0),
                "phone": "Mobi" in ua or "Android" in ua,
            }
        )
    return by_browser


def visits(by_browser: dict[tuple, list[dict]]) -> list[dict]:
    """One row per page a browser asked the web server for (a link followed inside the site
    asks the server for nothing, so these are arrivals and reloads), with the steps after it."""
    out = []
    for asked in by_browser.values():
        asked.sort(key=lambda r: r["start"])
        pages = [
            r
            for r in asked
            if r["status"] == 200
            and not NOT_A_PAGE.search(r["path"])
            and not r["path"].startswith("/reports")
        ]
        for i, page in enumerate(pages):
            until = min(
                page["start"] + VISIT_S,
                pages[i + 1]["start"] if i + 1 < len(pages) else float("inf"),
            )
            rest = [r for r in asked if page["start"] <= r["start"] < until and r is not page]
            files = [r for r in rest if r["path"].startswith("/static/")]
            connected = next((r for r in rest if r["path"].endswith("/_stcore/stream")), None)
            chart = next((r for r in files if "/PlotlyChart." in r["path"]), None)
            out.append(
                {
                    "at": page["start"],
                    "path": page["path"],
                    "phone": page["phone"],
                    "files": len(files),
                    "mb": sum(r["size"] for r in files) / 1e6,
                    "connected_s": connected["start"] - page["start"] if connected else None,
                    "chart_code_s": chart["end"] - page["start"] if chart else None,
                    "chart_code_took_s": chart["end"] - chart["start"] if chart else None,
                    "drawn_s": None,
                }
            )
    return sorted(out, key=lambda v: v["at"])


def add_server_time(cur: psycopg.Cursor, rows: list[dict]) -> None:
    """For each visit that connected: how long the server took to draw its page
    (site.page_view.load_ms, recorded when the drawing ends)."""
    for v in rows:
        if v["connected_s"] is None:
            continue
        connected = datetime.fromtimestamp(v["at"] + v["connected_s"], tz=UTC)
        page = v["path"].strip("/").split("/")[0] or "overview"
        cur.execute(
            "select load_ms from site.page_view where page = %s and load_ms is not null "
            "and viewed_at between %s and %s order by viewed_at limit 1",
            (page, connected, connected + timedelta(seconds=90)),
        )
        row = cur.fetchone()
        if row:
            v["drawn_s"] = row[0] / 1000


def text(rows: list[dict]) -> str:
    def s(x: float | None) -> str:
        return "∅" if x is None else f"{x:.1f}"

    lines = [
        "Seconds from the browser asking for the page. files = the site's own files it fetched",
        f"({FIRST_VISIT_FILES}+: it had none saved, a first visit); connected = it had run them",
        "and connected to the site; chart_code = the charts' file had arrived (and how long that",
        "one download took); server = how long the server then took to draw the page;",
        "first_chart = the earliest a chart could be on screen: connected + server, or",
        "chart_code if later. ∅ = not in the log (a tab still open has no connection entry).",
        "when | page | device | files | MB | connected | chart_code | (took) | server | first_chart",
    ]
    for v in rows[-SHOWN:]:
        ready = None
        if v["connected_s"] is not None and v["drawn_s"] is not None:
            ready = max(v["connected_s"] + v["drawn_s"], v["chart_code_s"] or 0)
        when = datetime.fromtimestamp(v["at"], tz=LOCAL_TZ).strftime("%b %d %H:%M:%S")
        lines.append(
            f"{when} | {v['path']} | {'phone' if v['phone'] else 'computer'} | {v['files']} | "
            f"{v['mb']:.1f} | {s(v['connected_s'])} | {s(v['chart_code_s'])} | "
            f"{s(v['chart_code_took_s'])} | {s(v['drawn_s'])} | {s(ready)}"
        )
    if len(rows) == 0:
        lines.append("(no page requests from people in this part of the log)")
    return "\n".join(lines)


def main(database_url: str, stream: TextIO, bots: bool = False) -> None:
    rows = visits(requests(stream, bots))
    try:
        with psycopg.connect(database_url, connect_timeout=5) as conn, conn.cursor() as cur:
            add_server_time(cur, rows[-SHOWN:])
    except psycopg.Error as exc:
        print(f"(server times not available: {str(exc).strip().splitlines()[0][:120]})")
    print(text(rows))
