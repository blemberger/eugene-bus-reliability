"""Routes: find your route, how reliable each route is (click a row for its report card), and
the charts for any route: times of day, the predictions, the trend."""

from __future__ import annotations

import streamlit as st
from common import (
    card,
    data_note,
    day_label,
    every_route_card,
    filter_buttons,
    filters_again,
    fmt_date,
    page_filters,
    predictions_card,
    require_db,
    require_marts,
    route_tiles,
    routes_by_service,
    times_of_day_card,
    trend_card,
)

require_db()
st.title("How reliable is my route?")
require_marts()
start, wt = page_filters()
period = f"{day_label(wt)} since {fmt_date(start)}"

# Find your route; every route in a table, then right under it the period and days buttons
# everything below follows; the chart by time of day and the predictions; the buttons again;
# the trend. The same order as the Overview and the report cards. Each card loads on its own
# (common.section).
with card():
    st.subheader("Find your route")
    every = routes_by_service()
    route_tiles(
        every.assign(
            _k=every["route_short_name"].astype(str).map(lambda v: (len(v), v))
        ).sort_values("_k")
    )
every_route_card(start, wt, period, key="routes_all")
filter_buttons()
times_of_day_card("routes_tod", start, wt, period)
predictions_card("routes_pred", start, wt, period)
filters_again()  # the period and days buttons again, between the two lower charts
trend_card("routes_trend")

data_note()
