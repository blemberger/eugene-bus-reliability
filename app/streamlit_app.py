"""Eugene Bus Watch (https://eugenebuswatch.com): top navigation across the pages.
Run locally with `make app`.

Every view is a script in app/views/; this file only wires them together.
"""

import logging
import os
from pathlib import Path

import streamlit as st

from eugene_bus_reliability import analytics

# the background query refresher (common.refresh_queries) runs cached queries outside a page,
# which Streamlit would otherwise warn about on every call
logging.getLogger("streamlit.runtime.scriptrunner_utils.script_run_context").setLevel(logging.ERROR)

STATIC = Path(__file__).parent / "static"
st.set_page_config(
    page_title="Eugene Bus Watch", page_icon=str(STATIC / "favicon.svg"), layout="wide"
)

# The site's look (static/site.css) and the things it does in the browser (static/site.js:
# following links between its pages without loading the site again, and the countdown to LTD's
# next update; static/hold.js: which of a loading section's placeholder and content shows).
# On the server the page already carries all three (seo_index.py); sent from here alone they
# arrived a moment after the first elements were drawn. Each script runs once, however often
# it is sent.
st.html(STATIC / "site.css")
st.html(
    f"<script>{(STATIC / 'hold.js').read_text()}\n{(STATIC / 'site.js').read_text()}</script>",
    unsafe_allow_javascript=True,
)

pages = [
    st.Page("views/overview.py", title="Overview", default=True),
    st.Page("views/map.py", title="Live map", url_path="map"),
    st.Page("views/stops.py", title="Stops", url_path="stops"),
    st.Page("views/routes.py", title="Routes", url_path="routes"),
    # one route's report card: no menu entry, reached from the Routes table or /route?route=...
    st.Page("views/route.py", title="Route", url_path="route", visibility="hidden"),
    # how far off LTD's real-time predictions are; the address stays /accuracy so old links
    # still work
    st.Page("views/accuracy.py", title="Predictions", url_path="accuracy"),
    st.Page("views/methods.py", title="Data & methods", url_path="methods"),
    # behind the scenes, linked from Data & methods rather than the menu
    st.Page("views/arrivals.py", title="Arrivals board", url_path="arrivals", visibility="hidden"),
    st.Page("views/status.py", title="Status", url_path="status", visibility="hidden"),
]
page = st.navigation(pages, position="top")
# the browser tab's (and a search result's) title: the question each page answers, in the
# words people search with; a stop's or a route's report card sets its own
TAB_TITLES = {
    "": "Eugene Bus Watch: how reliable are Eugene's buses?",
    "map": "Where are Eugene's buses right now? Live LTD bus map · Eugene Bus Watch",
    "stops": "How reliable is my bus stop? Every LTD stop · Eugene Bus Watch",
    "routes": "How reliable is my bus route? Every LTD route · Eugene Bus Watch",
    "accuracy": "How accurate are LTD's arrival predictions? · Eugene Bus Watch",
    "methods": "How we measure LTD's buses: data & methods · Eugene Bus Watch",
}
st.set_page_config(
    page_title=TAB_TITLES.get(page.url_path or "", f"{page.title} · Eugene Bus Watch")
)
# The site's name in the header goes to the home page. On the other pages Streamlit does that
# itself for a logo without a link of its own; on the home page it would be a dead picture, so
# there it links to the home page (site.js follows it in place: back to the top of the page).
home = None
if page.url_path in ("", None):
    try:
        host = st.context.headers.get("Host")
        scheme = st.context.headers.get("X-Forwarded-Proto", "http")
        home = f"{scheme}://{host}/" if host else None
    except Exception:  # noqa: BLE001 — no browser (tests, scripts)
        home = None
st.logo(str(STATIC / "wordmark.svg"), size="large", link=home)
# Google Analytics, when the server's .env names the site's id (eugene_bus_reliability/analytics.py)
if analytics.loader_js():
    st.html(f"<script>{analytics.loader_js()}</script>", unsafe_allow_javascript=True)
if os.environ.get("DATABASE_URL"):
    from common import (
        feed_banner,
        log_page_view,
        page_changed,
        page_failed,
        start_page_run,
        start_query_refresher,
        warm_up,
    )

    start_query_refresher()
    # which page this is, with the stop or route its report card is about: on a new one, each
    # part is being drawn for the first time (common.loading)
    page_changed(
        (
            page.url_path,
            st.query_params.get("stop") if page.url_path == "stops" else None,
            st.query_params.get("route") if page.url_path == "route" else None,
        )
    )
    try:
        feed_banner()
        # before the page, so that it is the same element on every page: after it, it took
        # the place of the next page's first container for as long as that page was loading
        warm_up()
        # the page view is counted with how long the page took to draw: its own script and
        # the sections that load beside it (common.section)
        run = start_page_run()
        try:
            page.run()
        finally:
            log_page_view(page.url_path or "overview", run)
    except Exception as exc:  # noqa: BLE001 — the visitor gets a line, the log the error
        page_failed(page.url_path or "overview", exc)
else:
    page.run()
