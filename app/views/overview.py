"""Overview (the home page): how late Eugene's buses run, by hour, for any route and stop; then a
look at each other page: every route, the busiest stops, the predictions, the trend, the live
map."""

from __future__ import annotations

import streamlit as st
from common import (
    data_note,
    day_label,
    every_route_card,
    every_stop_card,
    filter_buttons,
    filters_again,
    fmt_date,
    page_filters,
    predictions_card,
    q,
    require_db,
    require_marts,
    scope_from_address,
    times_of_day_card,
    trend_card,
)

require_db()
st.title("How reliable are Eugene's buses?")
st.html(
    "<p class='ebw-lede'>Every Lane Transit District bus at every stop, timed from its GPS "
    "reports and compared with the printed timetable.</p>"
)
require_marts()

# The period and days everything on the page follows. Their buttons are drawn under the first
# card, as on every page; they come again further down (filters_again).
start, wt = page_filters()
period = f"{day_label(wt)} since {fmt_date(start)}"

# The route and stop the page's three charts are about: one choice, offered in each of them
# and kept in the page's address by the first.
scope_from_address()
# Each card below is a section (common.section): it loads on its own, beside the others.
# When are buses late: any route, any stop, with the headline numbers for that choice.
times_of_day_card("ov", start, wt, period, headline=True, in_address=True)
filter_buttons()

# A look at each other page, each opening onto more: every route and the busiest stops (their
# rows open report cards), how far off the predictions are, the trend.
every_route_card(start, wt, period, key="ov_routes")
every_stop_card(start, wt, period[0].upper() + period[1:], "ov_stops", limit=30)
predictions_card("ov_pred", start, wt, period)
filters_again()  # the period and days buttons again, between the two lower charts
trend_card("ov_trend")

n_now = q("""
    select count(distinct vehicle_id) as n from rt.vehicle_position
    where position_timestamp > now() - interval '5 minutes'
""")["n"][0]
st.page_link(
    "views/map.py",
    label=f"{int(n_now or 0)} buses on the road right now: see them on the live map →",
)
data_note()
