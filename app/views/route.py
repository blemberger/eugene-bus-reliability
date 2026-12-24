"""One route's report card: its headline numbers, lateness by hour, each stop on it, the
predictions, lateness along the line, the trend, and the buses on it now.

Reached from the Routes table or directly at /route?route=<route_id> (bookmarkable).
"""

from __future__ import annotations

import re
from datetime import date

import pandas as pd
import plotly.graph_objects as go
import streamlit as st
from common import (
    BRAND,
    COL_TOWARD_NARROW,
    LINE_MAIN,
    MARKER_MAIN,
    MIN_RANGE,
    REPORT_TABLE_HEIGHT,
    Scope,
    back_button,
    band_runs,
    card,
    clean_headsign,
    clean_headsigns,
    col_ago,
    col_clock,
    current_fv,
    data_note,
    day_label,
    day_sql,
    days_suffix,
    empty_message,
    filter_buttons,
    filters_again,
    fmt_date,
    fmt_delay,
    fmt_range,
    headline_card,
    is_mobile,
    late_minutes,
    link_table,
    live,
    live_buses,
    live_marker,
    live_status_line,
    loading,
    local_times,
    minutes_axis,
    next_stops,
    not_enough,
    on_time_line,
    page_filters,
    place_join,
    predictions_card,
    q,
    range_columns,
    range_fields,
    range_scale,
    require_db,
    require_marts,
    route_now_card,
    route_order,
    route_tiles,
    route_timetable,
    routes_by_service,
    section,
    show_chart,
    since_sql,
    stop_choices,
    stop_link,
    table,
    times_of_day_card,
    timetable_card,
    trend_card,
)

require_db()
back_button("← All routes", page="views/routes.py")
title_slot = st.container()  # filled in once the route is known
require_marts()
start, wt = page_filters()
FV = str(current_fv())  # schedule version in force today
period = f"{day_label(wt)} since {fmt_date(start)}"

# the route comes from the page address (?route=...): every link to a route's report card
# carries it
routes = routes_by_service()
routes = routes.assign(
    _k=routes["route_short_name"].astype(str).map(lambda v: (len(v), v))
).sort_values("_k")
ids = routes["route_id"].astype(str).tolist()
if not ids:
    title_slot.title("How reliable is my route?")
    st.info("No routes in the current timetable yet.")
    st.stop()
short = dict(zip(ids, routes["route_short_name"].astype(str), strict=False))
long_of = dict(zip(ids, routes["route_long_name"].fillna("").astype(str), strict=False))
route_id = st.query_params.get("route")
no_such_route = None
if route_id not in ids:
    # the address may name the route as the buses do ("EmX") where LTD's data has a number,
    # or name a route the timetable no longer has (an old link, a search engine's)
    by_name = {name.lower(): rid for rid, name in short.items()}
    if route_id and route_id.lower() in by_name:
        route_id = by_name[route_id.lower()]
    else:
        no_such_route, route_id = route_id, ids[0]
    st.query_params["route"] = route_id
route_name = short[route_id]
long_name = long_of[route_id] if long_of[route_id] not in ("", route_name) else ""
full_name = route_name + (f" — {long_name}" if long_name else "")
st.set_page_config(page_title=f"Route {full_name}: how reliable? · Eugene Bus Watch")
title_slot.title(
    f"How reliable is route {route_name}" + (f" ({long_name})" if long_name else "") + "?"
)
if no_such_route:
    # (the name is shown only if it is a plain short one: it comes from the address, and the
    # note is drawn as Markdown)
    named = f" “{no_such_route}”" if re.fullmatch(r"[A-Za-z0-9 ]{1,8}", no_such_route) else ""
    st.info(
        f"LTD's timetable has no route{named} now, so this is route {route_name}. "
        "Every route is on the Routes page."
    )

# ---- direction: everything on the page follows it --------------------------------------------
dirs = q(
    f"""
    select direction_id, string_agg(distinct trip_headsign, ' / ') as headsigns
    from gtfs.trips where route_id = %s and feed_version_id = {FV}
    group by 1 order by 1
    """,
    (route_id,),
)


def _dir_label(direction_id: int, headsigns: str) -> str:
    raw = [h for h in str(headsigns).split(" / ") if h and h != "None"]
    clean = sorted({clean_headsign(h, route_name) for h in raw} - {""})
    if clean:
        return ("Toward " + " / ".join(clean))[:70]
    if raw:  # the headsign is only the route's own name
        return " / ".join(sorted(set(raw)))[:70] + f" (direction {direction_id})"
    return f"Direction {direction_id}"


dir_labels = {
    int(r["direction_id"]): _dir_label(int(r["direction_id"]), r["headsigns"])
    for _, r in dirs.iterrows()
    if pd.notna(r["direction_id"])
}
direction = None
if dir_labels:
    direction = st.segmented_control(
        "Direction",
        list(dir_labels.keys()),
        format_func=lambda d: dir_labels[d],
        default=next(iter(dir_labels)),
        key=f"route_dir_{route_id}",
    )
    if direction is None:  # clicking the selected option clears it; fall back to the first
        direction = next(iter(dir_labels))


def stops_along(route_id: str, direction: int | None, start: date, wt: str | None) -> pd.DataFrame:
    """Lateness at each stop of the route (in one direction), in the order the bus reaches
    them: one row per place along the route with at least 5 arrivals; `no` and `Stop` number
    it ('3. Olive & 11th') the same in the stop list, the table and the chart.

    Trips don't all make the same stops (some start or end part way, and a loop passes its
    first stop again at the end), so the order comes from fitting every trip's stops together
    (route_order), and each arrival is placed by its own trip's stop number (place_join): on a
    loop, leaving the first stop and arriving back there are two places."""
    if direction is not None:
        place_sql, place_params = place_join(route_id, direction)
        place = "coalesce(pl.place, pf.place, 9999)"
    else:  # a route the timetable gives no directions: each stop once, at its earliest place
        place_sql, place_params = "", ()
        place = "min(e.stop_sequence) over (partition by e.stop_id)"
    wt_clause, wt_params = day_sql(wt, "e.service_date", "e.weekday_type")
    along = q(
        f"""
        select place, min(stop_id) as stop_id, bool_or(is_timepoint) as is_timepoint,
               count(*) as n, avg(abs(delay_s)) as mean_abs,
               percentile_cont(0.5) within group (order by delay_s) as median_delay,
               percentile_cont(0.1) within group (order by delay_s) as p10,
               percentile_cont(0.9) within group (order by delay_s) as p90
        from (
            select e.stop_id::text as stop_id, e.is_timepoint, e.delay_s, {place} as place
            from marts.fct_stop_events e {place_sql}
            where e.route_id = %s and {since_sql(start, "e.service_date")}
              and e.status is not null {wt_clause}
              {"and e.direction_id = %s" if direction is not None else ""}
        ) x
        group by place having count(*) >= 5 order by place
        """,
        (*place_params, route_id, *wt_params, *(() if direction is None else (direction,))),
    )
    if along.empty:
        return along
    stop_names = q(
        f"select stop_id::text as stop_id, stop_name from gtfs.stops where feed_version_id = {FV}"
    )
    along = along.merge(stop_names, on="stop_id", how="left")
    along["stop_name"] = along["stop_name"].fillna("Stop")
    if direction is not None:
        along["no"] = along["place"].astype(int) + 1
    else:  # numbered by the stop list
        _no = {str(s): i + 1 for i, s in enumerate(stop_choices(route_id, None)["stop_id"])}
        along["no"] = [_no.get(str(s), 0) for s in along["stop_id"]]
    along["Stop"] = [f"{no}. {n}" for no, n in zip(along["no"], along["stop_name"], strict=False)]
    # the 8 in 10 only where enough buses were measured for one
    wide = along["n"] >= MIN_RANGE
    along["p10_s"] = along["p10"].astype(float).where(wide)
    along["p90_s"] = along["p90"].astype(float).where(wide)
    along["med_s"] = along["median_delay"].astype(float)
    return along


# ---- every stop on the route, in a table -------------------------------------------------
@section
def each_stop_card(route_id: str, direction: int | None, start: date, wt: str | None) -> None:
    with card("route_stops"):
        st.subheader(
            f"Each stop on route {route_name}{days_suffix()}",
            help=f"{period[0].upper() + period[1:]}, in the direction chosen above, in the order "
            "the bus reaches them. Click a column heading to sort.",
        )
        with loading("route_stops", REPORT_TABLE_HEIGHT):
            along = stops_along(route_id, direction, start, wt)
            if along.empty:
                st.caption(not_enough(start, wt))
                return
            lo, hi = range_scale(along, "p10_s", "p90_s")
            link_table(
                [
                    {
                        "href": stop_link(r.stop_id),
                        "hover": f"{r.stop_name}: {int(r.n):,} arrivals measured",
                        # numbered in the order the bus reaches them, and sorted that way
                        "stop": r.Stop,
                        "stop_s": int(r.no),
                        **range_fields(r.p10_s, r.med_s, r.p90_s, lo, hi, r.mean_abs),
                    }
                    for r in along.itertuples()
                ],
                [
                    {
                        "key": "stop",
                        "label": "Stop",
                        "width": "minmax(10em, 2fr)",
                        "bold": True,
                        "help": "In the order the bus reaches them. Sorts that way.",
                        "sort": "stop_s",
                        "first": "asc",
                    },
                    *range_columns(lo, hi),
                ],
                max_height=REPORT_TABLE_HEIGHT,
                key="route_stops",
                default_sort="stop:asc",
            )


# ---- along the route ------------------------------------------------------------------------
@section
def along_card(route_id: str, direction: int | None, start: date, wt: str | None) -> None:
    with card("route_along"):
        st.subheader(
            f"Lateness along route {route_name}{days_suffix()}",
            help="Lateness against the timetable at each stop, in the order the bus reaches them "
            "(left to right). The line is the typical bus; the shaded band is where 8 in 10 "
            "buses fell. A line climbing means the bus loses time against the timetable there; "
            "falling means the timetable has slack there. Hover a point for its stop and "
            "numbers.",
        )
        with loading("route_along", 460 if is_mobile() else 520):
            along = stops_along(route_id, direction, start, wt)
            if along.empty:
                st.caption(not_enough(start, wt))
                return
            along["label"] = along["Stop"].astype(str)
            if is_mobile():  # long stop names would leave little room for the plot on a phone
                along["label"] = [
                    t if len(t) <= 20 else t[:19].rstrip() + "…" for t in along["label"]
                ]
            for c in ("median_delay", "p10", "p90"):
                along[c] = along[c].astype(float) / 60
            stops_order = along["label"].tolist()
            fig = go.Figure()
            on_time_line(fig)
            wide = list(along["n"] >= MIN_RANGE)
            band_runs(fig, stops_order, list(along["p10"]), list(along["p90"]), wide, BRAND)
            fig.add_trace(
                go.Scatter(
                    x=stops_order,
                    y=along["median_delay"],
                    mode="lines+markers",
                    name="Typical bus",
                    legendrank=1,
                    line={"color": BRAND, "width": LINE_MAIN},
                    marker={"size": MARKER_MAIN},
                    hovertext=[
                        f"{name}<br>typical bus {fmt_delay(m)}<br>8 in 10 buses: "
                        + (
                            fmt_range(lo_, hi_)
                            if n >= MIN_RANGE
                            else f"shown from {MIN_RANGE} arrivals"
                        )
                        + f"<br>{int(n):,} arrivals"
                        for name, m, lo_, hi_, n in zip(
                            along["Stop"],
                            along["med_s"],
                            along["p10_s"],
                            along["p90_s"],
                            along["n"],
                            strict=False,
                        )
                    ],
                    hoverinfo="text",
                )
            )
            fig.update_layout(
                # a faint line up from each labelled stop, and a line to the axis under the
                # point hovered, so each point can be matched with its stop by eye
                xaxis={
                    "type": "category",
                    "categoryorder": "array",
                    "categoryarray": stops_order,
                    "tickangle": -45,
                    "title": "",
                    "showgrid": True,
                    "gridcolor": "#e9ecee",
                    "griddash": "dot",
                    "showspikes": True,
                    "spikemode": "across",
                    "spikedash": "dot",
                    "spikecolor": "#9aa0a6",
                    "spikethickness": 1,
                },
                yaxis=minutes_axis(
                    list(along["median_delay"])
                    + [v for v, w in zip(along["p10"], wide, strict=False) if w]
                    + [v for v, w in zip(along["p90"], wide, strict=False) if w]
                ),
                height=460 if is_mobile() else 520,
                legend={
                    "orientation": "h",
                    "yanchor": "bottom",
                    "y": 1.02,
                    "x": 0,
                    "xanchor": "left",
                },
                margin={"l": 10, "r": 10, "t": 30, "b": 10},
                hovermode="closest",
            )
            show_chart(fig)


# ---- right now: the buses on the route in this direction, in the order they come ------------
@live
def route_right_now(route_id: str, direction: int | None) -> None:
    live_status_line()
    buses = live_buses(route_id, direction)
    if buses.empty:
        st.caption(
            empty_message(
                f"No route {route_name} bus in this direction has reported in the last 10 minutes."
            )
        )
    else:
        # the next stop from where the bus actually is on its route (as on the Live map), else
        # LTD's
        geo = next_stops(buses, marker=live_marker()["fid"])
        if len(geo):
            g = geo.set_index(geo["vehicle_id"].astype(str))
            vid = buses["vehicle_id"].astype(str)
            placed = vid.isin(g.index)
            for to, frm in (("next_seq", "seq1"), ("next_stop", "name1"), ("next_time", "time1")):
                buses[to] = buses[to].astype(object).where(~placed, vid.map(g[frm]))
            buses["next_id"] = vid.map(g["stop_id1"])
        else:
            buses["next_id"] = None
        place = {}
        if direction is not None:
            place = route_order(route_id, direction, current_fv())[1]
        buses["place"] = [
            place.get((str(sid), int(seq))) if pd.notna(sid) and pd.notna(seq) else None
            for sid, seq in zip(buses["next_id"], buses["next_seq"], strict=False)
        ]
        buses = buses.sort_values("place", na_position="last")
        table(
            pd.DataFrame(
                {
                    "Bus": buses["vehicle_id"].astype(str),
                    "Toward": clean_headsigns(buses),
                    "Next stop": [
                        "—" if pd.isna(n) else (f"{int(pl) + 1}. {n}" if pd.notna(pl) else str(n))
                        for n, pl in zip(buses["next_stop"], buses["place"], strict=False)
                    ],
                    "Arrives": local_times(buses["next_time"]),
                    # text, so a bus LTD gives no time for shows blank rather than "None"
                    "Min late": [
                        "" if v is None or pd.isna(v) else f"{float(v):.1f}"
                        for v in late_minutes(buses["delay_s"])
                    ],
                    "Reported": local_times(buses["position_timestamp"]),
                }
            ),
            hide_index=True,
            width="stretch",
            column_config={
                "Bus": st.column_config.TextColumn("Bus", width=60),
                "Toward": COL_TOWARD_NARROW,
                "Next stop": st.column_config.TextColumn(
                    "Next stop", help="Numbered as in the table of stops above."
                ),
                "Arrives": col_clock("Arrives", buses["next_time"]),
                "Min late": st.column_config.TextColumn(
                    "Min late",
                    help="How late LTD's prediction for its next stop puts the bus, in minutes; "
                    "negative = early.",
                ),
                "Reported": col_ago("Reported"),
            },
        )
    st.page_link(
        "views/map.py", label="See them on the live map →", query_params={"route": route_id}
    )


# ---- the page: each card below loads on its own (common.section) -------------------------
# The route's numbers; the chart by time of day, then right under it the period and days
# buttons; every stop on the route; the predictions; the buttons again; the route's own detail
# and the trend (usually a flat line). Stop report cards are laid out the same way.
ON_ROUTE = (route_id, route_name)
IN_DIRECTION = ", in the direction chosen above"
headline_card(
    "route", start, wt, Scope(route_id, route_name), direction, " on this route vs timetable"
)
times_of_day_card(
    "route_tod",
    start,
    wt,
    period,
    fixed_route=ON_ROUTE,
    direction=direction,
    help_extra=IN_DIRECTION,
)
filter_buttons()
each_stop_card(route_id, direction, start, wt)
predictions_card(
    "route_pred",
    start,
    wt,
    period,
    fixed_route=ON_ROUTE,
    direction=direction,
    help_extra=IN_DIRECTION,
)
filters_again()  # the period and days buttons again, for everything below
along_card(route_id, direction, start, wt)
trend_card("route_trend", fixed_route=ON_ROUTE, direction=direction, help_extra=IN_DIRECTION + ".")

with card("route_now"):
    st.subheader(
        f"Right now on route {route_name}",
        help="Every bus on this route, in the direction chosen above, that reported in the last 10 "
        "minutes, in the order they come along the route: its next stop, when LTD predicts it "
        "there, and how late that puts it against the timetable (negative = early).",
    )
    route_right_now(route_id, direction)

# how late LTD expects each bus on the route to finish, as it has changed
route_now_card(route_id, route_name, direction)

# the plain timetable, folded away: for reference
if direction is not None:
    _way = dir_labels.get(direction, "")
    timetable_card(
        f"Timetable for route {route_name}" + (f", {_way[:1].lower()}{_way[1:]}" if _way else ""),
        f"route_{route_id}",
        lambda day: route_timetable(route_id, direction, day),
        note="One row per bus. The columns are the route's timepoints: the main stops with an "
        "exact time in the timetable, numbered as in the table of stops above; the bus passes "
        "the stops between them in between.",
    )

with card("route_others"):
    st.subheader("Other routes")
    route_tiles(routes[routes["route_id"].astype(str) != route_id])

data_note()
