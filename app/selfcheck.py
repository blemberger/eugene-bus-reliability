"""Render every dashboard page headlessly and report what a visitor would see.

Run by `make dump` and `make fetch-dump DEEP=1` (appended to dump.txt), or on its own:
python app/selfcheck.py
For each page: exceptions with their traceback, every error / warning / info message,
the size of every table, and what each chart and map contains. Then every route's own page,
one line each: an error box, or a page without its numbers or charts, is marked PROBLEM.
Uses Streamlit's own test runner, the same database (DATABASE_URL) and the same code as
`make app`. It draws each page with nothing kept, from the database: a few minutes of the
load of many visitors at once, which is why the quick dump leaves it out.
"""

from __future__ import annotations

import html
import json
import logging
import os
import re
import sys
import time
import traceback
from pathlib import Path
from urllib.parse import urlsplit

import pandas as pd

APP_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(APP_DIR))
# Streamlit warns "no runtime found" for every cached function when run outside a server.
os.environ.setdefault("STREAMLIT_LOGGER_LEVEL", "error")
logging.getLogger("streamlit").setLevel(logging.ERROR)

PAGES = [
    "views/overview.py",
    "views/map.py",
    "views/arrivals.py",
    "views/stops.py",
    "views/routes.py",
    "views/route.py",
    "views/accuracy.py",
    "views/methods.py",
    "views/status.py",
]


def section(title: str) -> None:
    print(f"\n== {title}")


def describe_db() -> None:
    url = os.environ.get("DATABASE_URL", "")
    if not url:
        print("DATABASE_URL is not set (run through `make`, which loads .env)")
        return
    u = urlsplit(url)
    print(
        f"app database: user={u.username} host={u.hostname} port={u.port} db={u.path.lstrip('/')}"
    )


def pick_examples() -> dict:
    """A real route and a real busy ordinary stop, so the deeper page states get exercised
    too."""
    import psycopg

    out = {}
    try:
        with psycopg.connect(os.environ["DATABASE_URL"]) as conn:
            row = conn.execute(
                """
                select t.route_id from rt.prediction_current p
                join gtfs.trips t on t.trip_id = p.trip_id
                where p.last_seen_at > now() - interval '10 minutes'
                group by 1 order by count(*) desc limit 1
                """
            ).fetchone()
            if row is None:
                row = conn.execute("select route_id from gtfs.routes limit 1").fetchone()
            out["route_id"] = row[0] if row else None
            row = conn.execute(
                """
                -- the busiest stop between timepoints (no times of its own in LTD's
                -- schedule): an ordinary stop, which most riders use
                select st.stop_id from gtfs.stop_times st
                where st.feed_version_id = (select max(feed_version_id) from gtfs.feed_version)
                group by 1
                order by bool_or(st.arrival_seconds is not null), count(*) desc limit 1
                """
            ).fetchone()
            out["stop_id"] = row[0] if row else None
    except Exception as exc:  # noqa: BLE001
        print(f"!! could not pick an example route/stop: {exc!r}")
    return out


def report(at, label: str, seconds: float) -> None:
    print(f"\n-- {label}  ({seconds:.1f} s)")
    titles = [t.value for t in at.title]
    if titles:
        print(f"   title: {titles[0]}")
    for e in at.exception:
        print(f"   EXCEPTION: {e.message}")
        for line in (e.stack_trace or [])[-12:]:
            print(f"      {line.rstrip()}")
    for kind in ("error", "warning", "info", "success"):
        for el in getattr(at, kind):
            print(f"   {kind.upper()}: {str(el.value)[:400]}")
    # (not the tile common.warm_up() keeps out of sight on every page, labelled "-")
    for i, m in enumerate(m for m in at.metric if m.label != "-"):
        print(f"   metric {i}: {m.label} = {m.value}")
    for h in at.get("html"):  # the live countdown (common.live_status_line), as text
        body = getattr(h.proto, "body", "") or ""
        text = " ".join(re.sub(r"<[^>]+>", " ", body).replace("&#9679;", "●").split())
        if body.lstrip().startswith("<div class='ebw-live'"):
            print(f"   COUNTDOWN: {text}")
    for i, df in enumerate(at.dataframe):
        v = df.value
        print(f"   table {i}: {v.shape[0]} rows × {v.shape[1]} cols {list(v.columns)[:8]}")
    # the site's own tables (common.link_table, drawn as HTML): rows and headings
    for i, h in enumerate(t for t in at.get("html") if "class='ebw-t'" in (t.proto.body or "")):
        body = h.proto.body
        rows = body.count("class='ebw-r'") + body.count("class='ebw-r'".replace("'", '"'))
        head = body.split("ebw-r ebw-h'>", 1)[-1].split("</div></div>", 1)[0]
        cols = [c for c in (re.sub(r"<[^>]+>", "|", head).split("|")) if c.strip()]
        cols = [html.unescape(c) for c in dict.fromkeys(cols)]
        print(f"   site table {i}: {rows} rows; headings {cols[:8]}")
    for i, ch in enumerate(at.get("plotly_chart")):
        try:
            spec = json.loads(ch.proto.spec)
            traces = spec.get("data", [])
            npts = []
            for tr in traces:
                x = tr.get("x")
                if isinstance(x, list):
                    npts.append(len(x))
                elif isinstance(x, dict) and "bdata" in x:
                    npts.append("binary")
                else:
                    npts.append(0 if x is None else "?")
            print(f"   chart {i}: {len(traces)} trace(s), points per trace {npts}")
        except Exception as exc:  # noqa: BLE001
            print(f"   chart {i}: could not read ({exc!r})")
    for i, deck in enumerate(at.get("deck_gl_json_chart")):
        try:
            spec = json.loads(deck.proto.json)
            layers = [
                (ly.get("@@type"), len(ly.get("data") or [])) for ly in spec.get("layers", [])
            ]
            print(f"   map {i}: layers (type, rows) {layers}")
        except Exception as exc:  # noqa: BLE001
            print(f"   map {i}: could not read ({exc!r})")


def quiet_streamlit_logs() -> None:
    for name in list(logging.root.manager.loggerDict):
        if name.startswith("streamlit"):
            logging.getLogger(name).setLevel(logging.ERROR)


def run_page(page: str, label: str, state: dict | None = None, params: dict | None = None) -> None:
    from streamlit.testing.v1 import AppTest

    quiet_streamlit_logs()

    import common

    try:
        at = AppTest.from_file(str(APP_DIR / "streamlit_app.py"), default_timeout=120)
        at.run()
        at.switch_page(page)
        for k, v in (state or {}).items():
            at.session_state[k] = v
        for k, v in (params or {}).items():  # the page address (?stop=..., ?route=...)
            at.query_params[k] = v
        # timed from an empty cache: the worst case, a visitor when nobody else has been
        # on the site since the last analysis build
        import streamlit as st

        st.cache_data.clear()
        common.clear_query_cache()
        common.QUERY_LOG.clear()
        t0 = time.monotonic()
        at.run()
        first = time.monotonic() - t0
        queries = sorted(common.QUERY_LOG, reverse=True)
        report(at, label, first)
        # the same page again, as a visitor clicking back to it would get it (cached queries)
        t0 = time.monotonic()
        at.run()
        print(
            f"   speed: {first:.1f} s with nothing cached, {time.monotonic() - t0:.1f} s cached; "
            f"{len(queries)} queries, {sum(q for q, _ in queries):.1f} s in the database"
        )
        for secs, sql in queries[:3]:
            if secs >= 0.2:
                print(f"   slow query {secs:.1f} s: {sql}")
    except Exception:  # noqa: BLE001
        print(f"\n-- {label}: the page test itself failed")
        print("   " + traceback.format_exc().replace("\n", "\n   "))


def every_route_report() -> None:
    """Every route's own page, one line each. The pages above cover one busy route; a route
    with little data, one direction or odd stops is where a page breaks, and nobody opens
    most of them on a given day."""
    from streamlit.testing.v1 import AppTest

    quiet_streamlit_logs()

    import common

    section("EVERY ROUTE'S PAGE (one line each; PROBLEM = an error box, or no numbers or charts)")
    try:
        routes = [str(r) for r in common.routes_by_service()["route_id"]]
    except Exception as exc:  # noqa: BLE001
        print(f"!! could not list the routes: {exc!r}")
        return
    bad = 0
    t_all = time.monotonic()
    for route_id in routes:
        try:
            at = AppTest.from_file(str(APP_DIR / "streamlit_app.py"), default_timeout=120)
            at.run()
            at.switch_page("views/route.py")
            at.query_params["route"] = route_id
            t0 = time.monotonic()
            at.run()
            took = time.monotonic() - t0
            numbers = len([m for m in at.metric if m.label != "-"])
            charts = len(at.get("plotly_chart"))
            tables = len([t for t in at.get("html") if "class='ebw-t'" in (t.proto.body or "")])
            title = at.title[0].value if at.title else "(no title)"
            wrong = [f"EXCEPTION {e.message}"[:200] for e in at.exception]
            if not numbers:
                wrong.append("no numbers")
            if not charts:
                wrong.append("no charts")
            said = [str(el.value)[:90] for el in [*at.error, *at.warning, *at.info]]
            bad += bool(wrong)
            print(
                f"   {'PROBLEM' if wrong else 'ok     '} route {route_id:>5s}  {took:4.1f} s  "
                f"{numbers} numbers, {charts} charts, {tables} tables  {title}"
                + (f"  | {'; '.join(wrong)}" if wrong else "")
                + (f"  | messages: {said}" if wrong and said else "")
            )
            for e in at.exception:
                for line in (e.stack_trace or [])[-6:]:
                    print(f"         {line.rstrip()}")
        except Exception:  # noqa: BLE001
            bad += 1
            print(f"   PROBLEM route {route_id:>5s}: the page test itself failed")
            print("      " + traceback.format_exc().strip().splitlines()[-1][:200])
    print(
        f"   {len(routes)} route pages in {time.monotonic() - t_all:.0f} s: "
        + ("every one drew its numbers and charts" if not bad else f"{bad} with a PROBLEM")
    )


def stop_names_report() -> None:
    """How LTD's stop names are rewritten for display (common.clean_stop_name), with examples."""
    import psycopg
    from common import stop_name_rule

    section("STOP NAMES as shown on the site (LTD's name -> readable name)")
    try:
        with psycopg.connect(os.environ["DATABASE_URL"]) as conn:
            names = [
                r[0]
                for r in conn.execute(
                    """
                    select distinct stop_name from gtfs.stops
                    where feed_version_id = (select max(feed_version_id) from gtfs.feed_version)
                      and location_type = 0
                    order by 1
                    """
                ).fetchall()
            ]
    except Exception as exc:  # noqa: BLE001
        print(f"!! could not read stop names: {exc!r}")
        return
    by_rule: dict[str | None, list[tuple[str, str]]] = {}
    for n in names:
        new, rule = stop_name_rule(n)
        by_rule.setdefault(rule, []).append((n, new))
    print(f"{len(names)} distinct stop names")
    for rule, pairs in by_rule.items():
        label = rule or "no rule matched (shown as LTD writes it, abbreviations expanded)"
        print(f"\n-- {label}: {len(pairs)}")
        shown = pairs if rule is None else pairs[:: max(1, len(pairs) // 8)][:8]
        for raw, new in shown[:60]:
            print(f"   {raw}  ->  {new}" if raw != new else f"   {raw}")


def next_stop_report() -> None:
    """Live map check: for the buses reporting now, compare LTD's own "next stop" (the first stop
    it still gives a time for) with the next stop worked out from the bus's position on its
    route (common.next_stops, what the map draws)."""
    import psycopg
    from common import next_stops

    section("LIVE MAP NEXT STOPS (LTD's next stop vs the bus's position on its route)")
    try:
        with psycopg.connect(os.environ["DATABASE_URL"]) as conn:
            cur = conn.execute(
                """
                with latest as (
                    select distinct on (vehicle_id) *
                    from rt.vehicle_position
                    where position_timestamp > now() - interval '10 minutes'
                    order by vehicle_id, position_timestamp desc
                )
                select vp.vehicle_id, vp.trip_id, vp.start_date, vp.latitude as lat,
                       vp.longitude as lon, vp.position_timestamp,
                       (select min(x.stop_sequence) from rt.prediction_current x
                         where x.trip_id = vp.trip_id and x.start_date = vp.start_date
                           and coalesce(x.arrival_time, x.departure_time)
                               >= vp.position_timestamp - interval '30 seconds') as next_seq,
                       exists (select 1 from gtfs.trips t where t.trip_id = vp.trip_id
                                 and t.feed_version_id = (select max(feed_version_id)
                                                          from gtfs.feed_version)) as in_schedule
                from latest vp
                """
            )
            cols = [d.name for d in cur.description]
            buses = pd.DataFrame(cur.fetchall(), columns=cols)
    except Exception as exc:  # noqa: BLE001
        print(f"!! could not read live buses: {exc!r}")
        return
    if buses.empty:
        print("no buses reporting in the last 10 minutes (normal overnight)")
        return
    geo = next_stops(buses)
    placed = buses.merge(geo, on="vehicle_id", how="left") if len(geo) else buses.assign(seq1=None)
    n = len(buses)
    ok = placed["seq1"].notna()
    print(f"buses reporting: {n}")
    print(f"  placed on their route (the map draws their next stops): {int(ok.sum())}")
    print(
        f"  not placed: no trip id {int(buses['trip_id'].isna().sum())}, trip not in the "
        f"schedule {int((buses['trip_id'].notna() & ~buses['in_schedule']).sum())}, other "
        f"{int((~ok).sum() - buses['trip_id'].isna().sum() - (buses['trip_id'].notna() & ~buses['in_schedule']).sum())}"
    )
    both = placed[ok & placed["next_seq"].notna()]
    if len(both):
        same = (both["next_seq"] == both["seq1"]).sum()
        behind = (both["next_seq"] < both["seq1"]).sum()
        ahead = (both["next_seq"] > both["seq1"]).sum()
        print(
            f"  LTD's next stop vs position-based, for {len(both)} buses with both: "
            f"same {int(same)}, LTD's is behind the bus {int(behind)}, LTD's is further on "
            f"{int(ahead)}"
        )
        odd = both[both["next_seq"] != both["seq1"]].head(8)
        for r in odd.itertuples():
            print(
                f"    bus {r.vehicle_id} trip {r.trip_id}: LTD next stop #{int(r.next_seq)}, "
                f"position says #{int(r.seq1)} ({r.name1}); along route {r.bus_frac:.3f}"
            )
    print(f"  LTD has no upcoming stop for {int(buses['next_seq'].isna().sum())} buses")


def main() -> None:
    section("APP SELF-CHECK (every page rendered headlessly, as `make app` would show it)")
    try:
        import streamlit
    except ImportError:
        print("streamlit is not installed here (the app extras); skipped")
        return
    print(f"python {sys.version.split()[0]} · streamlit {streamlit.__version__}")
    # visitors are shown no error details (.streamlit/config.toml); this report is for them
    streamlit.config.set_option("client.showErrorDetails", "full")
    describe_db()
    for page in PAGES:
        run_page(page, page)
    stop_names_report()
    next_stop_report()
    ex = pick_examples()
    if ex.get("route_id"):
        run_page(
            "views/arrivals.py",
            f"views/arrivals.py with route {ex['route_id']}",
            {"board_route": ex["route_id"]},
        )
        run_page(
            "views/map.py",
            f"views/map.py with route {ex['route_id']}",
            {"live_route": ex["route_id"]},
        )
        run_page(
            "views/route.py",
            f"views/route.py with route {ex['route_id']}",
            params={"route": ex["route_id"]},
        )
    if ex.get("stop_id"):
        run_page(
            "views/stops.py",
            f"views/stops.py with stop {ex['stop_id']}",
            params={"stop": ex["stop_id"]},
        )
        run_page(
            "views/accuracy.py",
            f"views/accuracy.py with stop {ex['stop_id']}",
            params={"stop": ex["stop_id"]},
        )
        # all data for one stop reads the monthly counts instead of the arrivals
        run_page(
            "views/accuracy.py",
            f"views/accuracy.py with stop {ex['stop_id']}, all data",
            params={"stop": ex["stop_id"]},
            state={"f_period": "all"},
        )
        run_page(
            "views/map.py",
            f"views/map.py with stop {ex['stop_id']}",
            {"live_stop_id": ex["stop_id"]},
        )
    every_route_report()
    print("\n(end of self-check)")


if __name__ == "__main__":
    main()
