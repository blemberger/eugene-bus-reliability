-- How many arrivals came no later than each of a set of seconds against what riders were told,
-- from 15 min early to 15 min late, as running counts: n_sle_m900s (15 min or more earlier than
-- told), ..., n_sle_0s, ..., n_sle_900s. Unlike percentiles, these add up across days, routes
-- and stops, so the site can find the typical bus and where 8 in 10 buses came, earlier or
-- later, for any period and choice (eugene_bus_reliability/signed.py lists the same thresholds).
{% macro signed_error_thresholds() %}
    {{ return([-900, -600, -480, -360, -300, -240, -180, -150, -120, -90, -60, -45, -30, -15,
               0, 15, 30, 45, 60, 90, 120, 150, 180, 240, 300, 360, 480, 600, 900]) }}
{% endmacro %}

{% macro signed_error_counts(col) %}
    {%- for t in signed_error_thresholds() %}
    (count(*) filter (where {{ col }} <= {{ t }}))::int
        as n_sle_{{ 'm' ~ (-t) if t < 0 else t }}s{{ "," if not loop.last }}
    {%- endfor %}
{% endmacro %}
