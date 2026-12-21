"""Stops: how late buses run at all stops together, how reliable is my stop, and how early
should I get there?"""

from __future__ import annotations

from datetime import date
from datetime import time as dtime

import pandas as pd
import pydeck as pdk
import streamlit as st
from common import (
    JUST_LEFT_MINUTES,
    REPORT_TABLE_HEIGHT,
    STOP_ROWS_PER_ROUTE,
    Scope,
    back_button,
    busy_stops,
    card,
    clean_headsigns,
    coming_now_card,
    current_fv,
    data_note,
    day_label,
    day_sql,
    days_suffix,
    every_stop_card,
    filter_buttons,
    filters_again,
    fmt_date,
    fmt_delay,
    headline_card,
    is_mobile,
    lateness,
    link_table,
    live,
    live_status_line,
    loading,
    not_enough,
    page_filters,
    predictions_card,
    q,
    range_columns,
    range_fields,
    range_scale,
    require_db,
    require_marts,
    route_link,
    search_stops,
    section,
    show_coming,
    show_left,
    since_sql,
    stop_buses,
    stop_tiles,
    stop_timetable,
    stops_with_numbers,
    times_of_day_card,
    timetable_card,
    trend_card,
)

require_db()
title_slot = st.container()  # the way back to every stop (once one is open) and the title
require_marts()
start, wt = page_filters()
period = f"{day_label(wt)} since {fmt_date(start)}"
PERIOD = period[0].upper() + period[1:]
FV = str(current_fv())  # schedule version in force today


# map colours for a stop's typical lateness (minutes behind the timetable)
LATENESS_BANDS = [
    (-1e9, -1, "#e6a100", "typically more than 1 min early"),
    (-1, 2, "#2e8b57", "typically within 1 min early to 2 min late"),
    (2, 5, "#e57373", "typically 2 to 5 min late"),
    (5, 1e9, "#b71c1c", "typically more than 5 min late"),
]


def lateness_color(minutes: float) -> list[int]:
    for lo, hi, colour, _ in LATENESS_BANDS:
        if lo <= minutes < hi:
            return [int(colour[i : i + 2], 16) for i in (1, 3, 5)] + [220]
    return [150, 150, 150, 200]


@section
def stops_map_card(start: date, wt: str | None) -> None:
    """Every stop on a map, coloured by its typical lateness; a click on a dot opens the stop."""
    with card("stops_map"):
        st.subheader(
            f"Every stop on the map{days_suffix()}",
            help="Each dot is a stop, coloured by how late its typical bus is against the "
            f"timetable. {PERIOD}; stops with at least 20 arrivals.",
        )
        with loading("stops_map", 555 if is_mobile() else 503):
            per = lateness(start, wt, "stop")
            if per.empty:
                st.caption(not_enough(start, wt))
                return
            shown = stops_with_numbers(per)
            shown["color"] = shown["typical"].map(lateness_color)
            shown["typical_txt"] = shown["typical"].map(lambda m: fmt_delay(m * 60))
            shown["code"] = shown["stop_code"].map(lambda c: f"#{c}" if c else "")
            picked_map = st.pydeck_chart(
                pdk.Deck(
                    layers=[
                        pdk.Layer(
                            "ScatterplotLayer",
                            id="stops",
                            # only what the dots and their hover text use
                            data=shown[
                                [
                                    "stop_id",
                                    "stop_name",
                                    "code",
                                    "routes",
                                    "typical_txt",
                                    "n",
                                    "lon",
                                    "lat",
                                    "color",
                                ]
                            ],
                            get_position="[lon, lat]",
                            get_fill_color="color",
                            get_line_color=[255, 255, 255],
                            stroked=True,
                            line_width_min_pixels=1,
                            get_radius=14,
                            radius_min_pixels=4,
                            radius_max_pixels=9,
                            pickable=True,
                        )
                    ],
                    initial_view_state=pdk.ViewState(latitude=44.05, longitude=-123.07, zoom=11.5),
                    map_style=None,
                    tooltip={
                        "html": "<b>{stop_name}</b> {code}<br/>routes {routes}<br/>typical bus "
                        "{typical_txt}<br/>{n} arrivals<br/>click to open this stop"
                    },
                ),
                height=460,
                on_select="rerun",
                selection_mode="single-object",
                key="stop_overview_map",
            )
            st.caption(
                "Typical bus: "
                + " · ".join(
                    f"<span style='color:{c}'>●</span> {label.replace('typically ', '')}"
                    for _, _, c, label in LATENESS_BANDS
                )
                + ". Click a stop to open it.",
                unsafe_allow_html=True,
            )
        objs = (picked_map.selection.objects or {}).get("stops") if picked_map is not None else None
        clicked = objs[0]["stop_id"] if objs else None
        # only a new click counts (the map keeps its last selection when it is drawn again)
        if clicked and clicked != st.session_state.get("stop_overview_last"):
            st.session_state["stop_overview_last"] = clicked
            st.query_params["stop"] = clicked
            st.rerun()


def stop_finder() -> None:
    """Search by name or sign number (matches appear as cards that open the stop), and the
    busiest stops as cards until something is typed."""
    example = q(f"""
        select stop_code, stop_name from gtfs.stops
        where feed_version_id = {FV} and location_type = 0 and stop_code is not null
          and stop_code <> ''
        order by stop_name limit 1
    """)
    hint = (
        f"Search: stop name or the number on the sign, e.g. {example['stop_name'][0]} or "
        f"{example['stop_code'][0]}"
        if not example.empty
        else "Search: stop name or the number on the sign"
    )
    query = st.text_input(
        "Stop name or the number on the sign",
        placeholder=hint,
        key="stop_search",
        label_visibility="collapsed",
    )
    if query:
        matches = search_stops(query)
        if matches.empty:
            st.warning("No stop matches that. Try part of a street name.")
        else:
            stop_tiles(matches)
    else:
        st.caption("Busy stops")
        stop_tiles(busy_stops(12))


def routes_here(stop_id: str, start: date, wt: str | None) -> pd.DataFrame:
    """Lateness at the stop for each route and direction that serves it, with the name each
    goes by here (`label`): just the route where it passes in one direction, 'route →
    destination' where it passes in both."""
    wt_clause, wt_params = day_sql(wt)
    by_route = q(
        f"""
        select route_id, route_short_name as route, direction_id, count(*) as n,
               avg(abs(delay_s)) as mean_abs,
               percentile_cont(0.5) within group (order by delay_s) as median_delay,
               percentile_cont(0.1) within group (order by delay_s) as p10,
               percentile_cont(0.9) within group (order by delay_s) as p90,
               percentile_cont(0.05) within group (order by delay_s) as p05
        from marts.fct_stop_events
        where stop_id = %s and status is not null and {since_sql(start)} {wt_clause}
        group by 1, 2, 3 order by 2, 3
        """,
        (stop_id, *wt_params),
    )
    if by_route.empty:
        return by_route
    headsigns = q(
        f"""
        select distinct t.route_id, r.route_short_name as route, t.direction_id,
               t.trip_headsign as headsign
        from gtfs.stop_times st
        join gtfs.trips t on t.trip_id = st.trip_id and t.feed_version_id = st.feed_version_id
        join gtfs.routes r on r.route_id = t.route_id and r.feed_version_id = t.feed_version_id
        where st.stop_id = %s and st.feed_version_id = {FV}
        """,
        (stop_id,),
    )
    headsigns["headsign"] = clean_headsigns(headsigns)
    hs = (
        headsigns[headsigns["headsign"] != ""]
        .groupby(["route", "direction_id"])["headsign"]
        .agg(lambda x: " / ".join(sorted(set(x))[:2]))
        .reset_index()
    )
    tbl = by_route.merge(hs, on=["route", "direction_id"], how="left")
    both_ways = set(tbl.groupby("route")["direction_id"].nunique().loc[lambda s: s > 1].index)
    tbl["label"] = [
        (f"{r} → {h}" if isinstance(h, str) and h else f"{r} (direction {d})")
        if r in both_ways
        else r
        for r, h, d in zip(tbl["route"], tbl["headsign"], tbl["direction_id"], strict=False)
    ]
    for c in ("median_delay", "p10", "p90"):
        tbl[c] = tbl[c].astype(float)
    return tbl.assign(rkey=tbl["route"].astype(str).map(lambda v: (len(v), v))).sort_values(
        ["rkey", "direction_id"]
    )


def early_fields(p05, n) -> dict:
    """'Be early by': minutes before the scheduled time to be at the stop to catch 19 buses in
    20 (the 5th percentile of lateness); on time when those are no more than 30 s early."""
    if n < 20 or p05 is None or pd.isna(p05):
        return {"early": "—", "early_s": None}
    m = 0.0 if p05 >= -30 else float(round(-float(p05) / 60))
    return {"early": "on time" if m == 0 else f"{m:.0f} min", "early_s": m}


# ---- each route here, in a table ---------------------------------------------------------
@section
def each_route_card(stop_id: str, name: str, start: date, wt: str | None) -> None:
    with card("stop_routes"):
        st.subheader(
            f"Each route at {name}{days_suffix()}",
            help=f"{PERIOD}. Click a column heading to sort.",
        )
        with loading("stop_routes", 80):
            tbl = routes_here(stop_id, start, wt)
            if tbl.empty:
                st.info("No scored arrivals at this stop in the selected period yet.")
                return
            lo, hi = range_scale(tbl, "p10", "p90")
            link_table(
                [
                    {
                        "href": route_link(r.route_id),
                        "hover": f"Route {r.route} here: {int(r.n):,} arrivals measured",
                        "route": r.route,
                        "toward": r.headsign if isinstance(r.headsign, str) else "",
                        **range_fields(r.p10, r.median_delay, r.p90, lo, hi, r.mean_abs),
                        **early_fields(r.p05, r.n),
                    }
                    for r in tbl.itertuples()
                ],
                [
                    {"key": "route", "label": "Route", "width": "3.8em", "bold": True},
                    {"key": "toward", "label": "Toward", "width": "minmax(6em, 1.2fr)"},
                    *range_columns(lo, hi),
                    {
                        "key": "early",
                        "label": "Be early by",
                        "width": "6.6em",
                        "num": True,
                        "help": "How many minutes before the scheduled time to be at the stop "
                        "to catch 19 buses in 20 (a route needs 20 arrivals here). On time: the "
                        "earliest buses are no more than 30 seconds early. Sorts the most first.",
                        "sort": "early_s",
                        "first": "desc",
                    },
                ],
                key="stop_routes",
                default_sort="route:asc",
                max_height=REPORT_TABLE_HEIGHT,
            )


# ---- each scheduled bus ---------------------------------------------------------------------
MIN_DEPARTURE_DAYS = 5  # fewer days than this make a poor "8 in 10"


@section
def departures_card(stop_id: str, name: str, start: date, wt: str | None) -> None:
    with card("stop_departures"):
        st.subheader(
            f"Each scheduled departure from {name}{days_suffix()}",
            help="How each scheduled bus of this route runs here against the timetable, day after "
            "day: minutes off on average, the typical day, and the range 8 days in 10 fell in. A "
            f"departure shows once it has been measured on {MIN_DEPARTURE_DAYS} days; hover a row "
            f"for how many. {PERIOD}.",
        )
        with loading("stop_departures", 610):
            tbl = routes_here(stop_id, start, wt)
            if tbl.empty:
                st.caption(not_enough(start, wt))
                return
            pairs = list(zip(tbl["route"], tbl["direction_id"], strict=False))
            labels = dict(zip(pairs, tbl["label"], strict=False))
            usual_key = st.selectbox(
                "Route",
                pairs,
                format_func=lambda k: labels.get(k, str(k[0])),
                key=f"usual_route_{stop_id}",
            )
            wt_clause, wt_params = day_sql(wt)
            usual = q(
                f"""
                select to_char(scheduled_arrival at time zone 'America/Los_Angeles', 'HH24:MI')
                           as sched,
                       weekday_type, count(*) as n, avg(abs(delay_s)) as mean_abs,
                       percentile_cont(0.5) within group (order by delay_s) as median_delay,
                       percentile_cont(0.1) within group (order by delay_s) as p10,
                       percentile_cont(0.9) within group (order by delay_s) as p90
                from marts.fct_stop_events
                where stop_id = %s and route_short_name = %s
                  and direction_id is not distinct from %s
                  and status is not null and {since_sql(start)} {wt_clause}
                group by 1, 2 having count(*) >= {MIN_DEPARTURE_DAYS}
                """,
                (
                    stop_id,
                    usual_key[0],
                    None if pd.isna(usual_key[1]) else int(usual_key[1]),
                    *wt_params,
                ),
            )
            if usual.empty:
                st.caption(
                    "Not enough days yet: a scheduled bus shows once it has been measured on "
                    f"{MIN_DEPARTURE_DAYS} days ({period})."
                )
                return
            hhmm = usual["sched"].str.split(":", expand=True).astype(int)
            usual["minute"] = hhmm[0] * 60 + hhmm[1]
            # service-day order: 4 am first, after-midnight trips last
            usual["service_min"] = (usual["minute"] - 240) % 1440
            usual = usual.sort_values("service_min")
            for c in ("median_delay", "p10", "p90", "mean_abs"):
                usual[c] = usual[c].astype(float)
            u_lo, u_hi = range_scale(usual, "p10", "p90")
            days_word = {"weekday": "Weekdays", "saturday": "Saturdays", "sunday": "Sundays"}
            cols = [
                {
                    "key": "sched",
                    "label": "Scheduled here",
                    "width": "minmax(6em, 1fr)",
                    "bold": True,
                    "sort": "sched_s",
                    "first": "asc",
                },
                *range_columns(u_lo, u_hi),
            ]
            if wt is None:  # all days: weekday and weekend timetables differ, so say which
                cols.insert(1, {"key": "runs", "label": "Runs", "width": "minmax(5.5em, 0.8fr)"})
            link_table(
                [
                    {
                        "hover": f"Measured on {int(r.n)} days",
                        "sched": dtime(int(r.minute) // 60 % 24, int(r.minute) % 60)
                        .strftime("%I:%M %p")
                        .lstrip("0")
                        .lower(),
                        "sched_s": int(r.service_min),
                        "runs": days_word.get(r.weekday_type, ""),
                        **range_fields(r.p10, r.median_delay, r.p90, u_lo, u_hi, r.mean_abs),
                    }
                    for r in usual.itertuples()
                ],
                cols,
                max_height=520,
                key="stop_usual",
                default_sort="sched:asc",
            )


# ---- right now at this stop ------------------------------------------------------------
@live
def stop_right_now(stop_id: str) -> None:
    live_status_line()
    coming, left = stop_buses(stop_id)
    n = STOP_ROWS_PER_ROUTE
    st.markdown(f"**Coming up (next {n} of each route)**")
    show_coming(coming, "No buses scheduled at this stop in the next 36 hours.")
    st.markdown(f"**Just left (last {JUST_LEFT_MINUTES} minutes)**")
    show_left(left, f"No bus has left this stop in the last {JUST_LEFT_MINUTES} minutes.")


# ---- nearby stops: across the street, the next one along ------------------------------------
@section
def nearby_card(stop_id: str, name: str) -> None:
    near = q(
        f"""
        select s.stop_id, s.stop_name, s.stop_code
        from gtfs.stops s, gtfs.stops here
        where here.stop_id = %s and here.feed_version_id = {FV} and s.feed_version_id = {FV}
          and s.location_type = 0 and s.stop_id <> here.stop_id
          -- stops with a report card to open: measured in the last 30 days (mart_lateness)
          and s.stop_id in (select stop_id from marts.mart_lateness
                            where period = '30d' and days = 'all' and stop_id is not null)
        order by st_distance(s.geom::geography, here.geom::geography)
        limit 8
        """,
        (stop_id,),
    )
    if not near.empty:
        with card("stop_near"):
            st.subheader(f"Stops near {name}")
            stop_tiles(near)


def _all_stops() -> None:
    """Back to the list of every stop."""
    st.query_params.pop("stop", None)


def every_stop_page() -> None:
    """No stop chosen: find one; every stop in a table, then right under it the period and
    days buttons everything below follows; every stop on a map, all stops together by time of
    day and the predictions; the buttons again; the trend. The same order as the Routes page.
    Each card loads on its own (common.section)."""
    title_slot.title("How reliable is my stop?")
    with card("stops_find"):
        st.subheader("Find your stop")
        # the twelve busy stops: two rows of tiles, or one under the other on a phone
        with loading("stops_find", 812 if is_mobile() else 300):
            stop_finder()
    every_stop_card(start, wt, PERIOD)
    filter_buttons()
    stops_map_card(start, wt)
    times_of_day_card("stops_tod", start, wt, period)
    predictions_card("stops_pred", start, wt, period)
    filters_again()  # the period and days buttons again, between the two lower charts
    trend_card("stops_trend")


def stop_report_page(stop_id: str) -> None:
    """One stop's report card: its numbers; the chart by time of day, then right under it the
    period and days buttons; each route here; the predictions; the buttons again; the trend,
    each scheduled bus, and what is happening at the stop now. Route report cards are laid out
    the same way."""
    found = q(
        "select stop_id, stop_code, stop_name, stop_lat, stop_lon from gtfs.stops "
        f"where stop_id = %s and feed_version_id = {FV}",
        (stop_id,),
    )
    with title_slot:
        back_button("← All stops", on_click=_all_stops)
        if found.empty:
            st.title("How reliable is my stop?")
            st.warning("That stop isn't in the current timetable.")
            return
    stop = found.iloc[0]
    name = str(stop["stop_name"])
    code = f" (#{stop['stop_code']})" if stop["stop_code"] else ""
    # the sign number stays in the browser tab's title (what a search shows), and goes on the
    # line under the heading rather than in it
    st.set_page_config(page_title=f"{name}{code}: how reliable? · Eugene Bus Watch")
    with title_slot:
        st.title(f"How reliable is the stop at {name}?")
        st.markdown(
            (f"Stop #{stop['stop_code']} · " if stop["stop_code"] else "")
            + "[Where is it? Open in Google Maps ↗](https://www.google.com/maps/search/"
            f"?api=1&query={float(stop['stop_lat']):.6f},{float(stop['stop_lon']):.6f})"
        )
    at_stop = (stop_id, name)
    headline_card(
        "stop", start, wt, Scope(stop_id=stop_id, stop_name=name), what=" here vs timetable"
    )
    times_of_day_card("stop_tod", start, wt, period, fixed_stop=at_stop)
    filter_buttons()
    each_route_card(stop_id, name, start, wt)
    predictions_card("stop_pred", start, wt, period, fixed_stop=at_stop)
    filters_again()  # the period and days buttons again, for everything below
    trend_card("stop_trend", fixed_stop=at_stop)
    departures_card(stop_id, name, start, wt)
    with card("stop_now"):
        st.subheader(
            f"Right now at {name}",
            help="The next buses of each route and direction, however far away, and any that "
            f"left in the last {JUST_LEFT_MINUTES} minutes. Arrives and In are LTD's predictions "
            "where it has one; LTD only predicts trips that are about to run, so later buses "
            "show the timetable. Likely in corrects LTD's prediction by how far off it has "
            "usually been (same route, time of day, minutes ahead). Min late compares with the "
            "timetable; negative = early.",
        )
        stop_right_now(stop_id)
    # the predictions for the buses coming here, as they have changed
    coming_now_card(stop_id, name)
    # the plain timetable, folded away: for reference
    timetable_card(
        f"Timetable at {name}, every route",
        f"stop_{stop_id}",
        lambda day: stop_timetable(stop_id, day),
    )
    nearby_card(stop_id, name)


# The stop comes from the page address only (?stop=...), so the Stops tab, the "All stops"
# button and the browser's back button always lead to the list of every stop.
if st.query_params.get("stop"):
    stop_report_page(st.query_params["stop"])
else:
    every_stop_page()
data_note()
