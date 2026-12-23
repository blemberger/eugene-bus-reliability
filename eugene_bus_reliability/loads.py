"""How long visits took to load, step by step, as the web server and the site recorded them.

A browser that has never been here fetches the site's files, runs them, connects to the site,
and only then asks for its page; the page's charts need a large file of their own. Caddy's
access log has when each of those requests started and ended, and site.page_view has how long
the server took to draw the page. Put together per visit, they show where a slow first visit
spent its time. `make server-dump` pipes the newest part of the access log into `loads`.

The second report is what the browsers themselves say they showed. Each page view sends one
line to /seen (app/static/seen.js, in the page): when its title was on screen, when every
section had its content, whether the visitor left or 30 s passed before that, and any section
left empty or out of sight, error box or file that failed to load. Nothing on the server can
see that: a page the server drew in half a second can stand empty in the browser for ten, and
one browser can show a page another leaves blank, so each line says which browser it was.
"""

from __future__ import annotations

import json
import re
import statistics
from collections import defaultdict
from datetime import UTC, datetime, timedelta
from typing import TextIO
from urllib.parse import parse_qsl, urlsplit

import psycopg

from eugene_bus_reliability.visitors import BOTS, LOCAL_TZ, NOT_A_PAGE

# what belongs to one visit: requests from the same browser this long after it asked for a page
VISIT_S = 45
# a browser that fetched at least this many of the site's files had none of them saved
FIRST_VISIT_FILES = 40
SHOWN = 20
# the browsers' own reports: how many are listed, and how long a visitor who left had to have
# waited for it to be listed with the problems
SEEN_SHOWN = 30
LEFT_WAITING_S = 4.0
# A browser's family and main version, from the name it sends. The first that matches: Edge
# and Opera also call themselves Chrome, and every one of them Safari. On an iPhone or iPad
# all of them draw pages with Safari's engine, whatever their name.
BROWSERS = (
    ("Firefox for iOS", re.compile(r"FxiOS/(\d+)")),
    ("Chrome for iOS", re.compile(r"CriOS/(\d+)")),
    ("Edge", re.compile(r"Edg(?:e|A|iOS)?/(\d+)")),
    ("Opera", re.compile(r"OPR/(\d+)")),
    ("Samsung Internet", re.compile(r"SamsungBrowser/(\d+)")),
    ("Firefox", re.compile(r"Firefox/(\d+)")),
    ("Chrome", re.compile(r"Chrome/(\d+)")),
    ("Safari", re.compile(r"Version/(\d+)\S* (?:Mobile/\S+ )?Safari/")),
)


def browser(ua: str) -> str:
    """'Firefox 146', 'Safari 26', ...; '' for a name that is none of the known ones."""
    for name, pattern in BROWSERS:
        found = pattern.search(ua)
        if found:
            return f"{name} {found.group(1)}"
    return ""


def device(v: dict) -> str:
    return ("phone" if v["phone"] else "computer") + (f" ({v['browser']})" if v["browser"] else "")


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
        uri = urlsplit(request.get("uri", ""))
        seen = uri.path == "/seen"  # a browser's report of what it showed: sent as a POST
        if not seen and request.get("method") != "GET":
            continue
        if not ua or (BOTS.search(ua) and not bots):
            continue
        by_browser[(request.get("client_ip") or request.get("remote_ip"), ua)].append(
            {
                "path": uri.path or "/",
                "query": uri.query if seen else "",
                "start": start,
                "end": end,
                "status": entry.get("status"),
                "size": int(entry.get("size") or 0),
                "phone": "Mobi" in ua or "Android" in ua,
                "browser": browser(ua),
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
                    "browser": page["browser"],
                    "files": len(files),
                    "mb": sum(r["size"] for r in files) / 1e6,
                    "connected_s": connected["start"] - page["start"] if connected else None,
                    "chart_code_s": chart["end"] - page["start"] if chart else None,
                    "chart_code_took_s": chart["end"] - chart["start"] if chart else None,
                    "drawn_s": None,
                }
            )
    return sorted(out, key=lambda v: v["at"])


def seen(by_browser: dict[tuple, list[dict]]) -> list[dict]:
    """The page views the browsers reported (app/static/seen.js), oldest first."""
    out = []
    for asked in by_browser.values():
        for r in asked:
            if r["path"] != "/seen":
                continue
            said = dict(parse_qsl(r["query"], keep_blank_values=True))

            def number(key: str, said: dict = said) -> int:
                try:
                    return max(0, int(said.get(key) or 0))
                except ValueError:
                    return 0

            out.append(
                {
                    "at": r["end"],
                    "page": (said.get("p") or "?")[:60],
                    "phone": r["phone"],
                    "browser": r["browser"],
                    "loaded": said.get("k") == "load",  # the site was loaded; else a link in it
                    "why": said.get("r") or "?",  # done, slow (30 s passed), late, left
                    "title_s": number("t") / 1000,
                    "first_s": number("f") / 1000,
                    "all_s": number("a") / 1000,  # until complete, or until this report
                    "sections": number("n"),
                    "waiting": number("w"),
                    "empty": [e for e in (said.get("e") or "").split(",") if e][:6],
                    # its content is in the page and takes up its room, but can't be seen
                    "hidden": [e for e in (said.get("h") or "").split(",") if e][:6],
                    "error_boxes": number("x"),
                    "files_failed": number("s"),
                    "script_errors": number("j"),
                    "background": said.get("b") == "1",
                    "cover": said.get("c") == "1",  # the loading screen was still up
                }
            )
    return sorted(out, key=lambda v: v["at"])


def problem(v: dict) -> str:
    """What was wrong with a reported page view, in words; '' when nothing was."""
    parts = []
    still = f"{v['waiting']} of {v['sections']} sections still loading"
    if v["cover"]:
        still = "the loading screen still up"
    if v["why"] == "slow":
        parts.append(f"NOT COMPLETE AFTER 30 s: {still}")
    elif v["why"] == "late":
        parts.append(f"complete only after {v['all_s']:.0f} s")
    elif v["why"] == "left" and v["all_s"] >= LEFT_WAITING_S and (v["waiting"] or v["cover"]):
        parts.append(f"the visitor LEFT after {v['all_s']:.1f} s: {still}")
    if v["empty"]:
        parts.append("EMPTY SECTION: " + ", ".join(v["empty"]))
    if v["hidden"]:
        parts.append("CONTENT THERE BUT NOT VISIBLE: " + ", ".join(v["hidden"]))
    if v["error_boxes"]:
        parts.append(f"{v['error_boxes']} ERROR BOX(ES) on the page")
    if v["files_failed"]:
        parts.append(f"{v['files_failed']} of the site's FILES FAILED to load")
    return "; ".join(parts)


def seen_text(rows: list[dict]) -> str:
    def when(v: dict) -> str:
        return datetime.fromtimestamp(v["at"], tz=LOCAL_TZ).strftime("%b %d %H:%M:%S")

    def who(v: dict) -> str:
        return (
            f"{when(v)} | {v['page']} | {device(v)} | "
            f"{'loaded the site' if v['loaded'] else 'link in the site'}"
        )

    lines = [
        "Each page view reports itself once (app/static/seen.js): complete, not complete after",
        "30 s, or left before it was. Seconds are from the browser asking for the site (loaded",
        "the site) or from the click (link in the site). A view left within 1.5 s isn't reported.",
    ]
    if not rows:
        return "\n".join([*lines, "(no reports in this part of the log)"])
    bad = [(v, problem(v)) for v in rows]
    bad = [(v, what) for v, what in bad if what]
    done = [v for v in rows if v["why"] == "done" and not v["background"]]
    lines.append(f"{len(rows)} reports since {when(rows[0])}; {len(bad)} with a problem.")
    by_name: dict[str, list[int]] = defaultdict(lambda: [0, 0])
    for v, what in [(v, problem(v)) for v in rows]:
        by_name[v["browser"] or "other"][0] += 1
        by_name[v["browser"] or "other"][1] += bool(what)
    lines.append(
        "  by browser (reports, with a problem): "
        + "; ".join(f"{name}: {n}, {b}" for name, (n, b) in sorted(by_name.items()))
    )
    for label, some in (
        ("loaded the site", [v for v in done if v["loaded"]]),
        ("link in the site", [v for v in done if not v["loaded"]]),
    ):
        if some:
            slowest = max(some, key=lambda v: v["all_s"])
            lines.append(
                f"  {label}, complete: {len(some)}; every section had its content after "
                f"{statistics.median(v['all_s'] for v in some):.1f} s (median), "
                f"{slowest['all_s']:.1f} s at the slowest ({slowest['page']}, {when(slowest)})"
            )
    if bad:
        lines.append("PROBLEMS, newest last:")
        lines += [f"{who(v)} | {what}" for v, what in bad[-SEEN_SHOWN:]]
    else:
        lines.append(
            "PROBLEMS: none (no empty or hidden section, error box, failed file or long wait)."
        )
    lines.append("THE LATEST, newest last (seconds until: title | first section | all sections):")
    lines.append("when | page | device | arrived by | title | first | all | note")
    for v in rows[-SEEN_SHOWN:]:
        if v["why"] in ("done", "late"):
            times = (
                f"{v['title_s']:.1f} | {f'{v["first_s"]:.1f}' if v['first_s'] else '-'} | "
                f"{v['all_s']:.1f}"
            )
            note = f"{v['sections']} sections"
        else:
            times = f"{f'{v["title_s"]:.1f}' if v['title_s'] else '-'} | - | -"
            note = (
                f"{'left' if v['why'] == 'left' else 'not complete'} after {v['all_s']:.1f} s, "
                f"{v['waiting']} of {v['sections']} sections still loading"
            )
        if v["background"]:
            note += "; tab in the background (times don't count)"
        if v["script_errors"]:
            note += f"; {v['script_errors']} script error(s)"
        lines.append(f"{who(v)} | {times} | {note}")
    return "\n".join(lines)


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
            f"{when} | {v['path']} | {device(v)} | {v['files']} | "
            f"{v['mb']:.1f} | {s(v['connected_s'])} | {s(v['chart_code_s'])} | "
            f"{s(v['chart_code_took_s'])} | {s(v['drawn_s'])} | {s(ready)}"
        )
    if len(rows) == 0:
        lines.append("(no page requests from people in this part of the log)")
    return "\n".join(lines)


def main(database_url: str, stream: TextIO, bots: bool = False) -> None:
    by_browser = requests(stream, bots)
    rows = visits(by_browser)
    try:
        with psycopg.connect(database_url, connect_timeout=5) as conn, conn.cursor() as cur:
            add_server_time(cur, rows[-SHOWN:])
    except psycopg.Error as exc:
        print(f"(server times not available: {str(exc).strip().splitlines()[0][:120]})")
    print(text(rows))
    print("\n== WHAT VISITORS' BROWSERS SHOWED (title, sections, anything empty or broken)")
    print(seen_text(seen(by_browser)))
