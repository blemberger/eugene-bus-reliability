-- Each vehicle position placed along its trip's route shape: how far along the route (0..1)
-- and how far off it (metres). The positions of a trip are walked in time order along the
-- shape (macros/shape_walk.sql), each placed on the first pass of the shape ahead of where the
-- bus had got to, within the distance it could have travelled since its previous report. On
-- routes that use the same street twice (out and back, or a loop), the nearest point on the
-- whole shape could be the other pass, which would mark stops in between as passed too early.
-- Built incrementally (macros/incremental.sql), and within the days a build recomputes only the
-- trips with a report since the last build are walked again: a trip's rows depend on nothing
-- but its own reports and its shape, so a trip with the same number of reports, the same latest
-- report and the same schedule version (feed_version_id, kept on each row for this) keeps the
-- rows it has. The walk is the slowest step of a build, and a build sees new reports for only
-- the few dozen trips on the road since the last one.

{{ config(
    materialized='incremental',
    incremental_strategy='delete+insert',
    unique_key='service_date',
    indexes=[
        {'columns': ['trip_id', 'service_date', 'ts']},
        {'columns': ['service_date']},
    ]
) }}

{#- a table built before the rows carried feed_version_id has nothing to keep: every trip of
    the days being recomputed is walked, as before, and the column is added -#}
{%- set reuse = false -%}
{%- if is_incremental() -%}
    {%- set columns = adapter.get_columns_in_relation(this) | map(attribute='name') | map('lower') | list -%}
    {%- set reuse = 'feed_version_id' in columns -%}
{%- endif %}

with trip_shape as (
    select fv.service_date, t.feed_version_id, t.trip_id, l.line_m
    from {{ ref('int_feed_version_by_date') }} fv
    join {{ ref('stg_gtfs__trips') }} t on t.feed_version_id = fv.feed_version_id
    join {{ ref('int_shape_lines') }} l on l.shape_id = t.shape_id and l.feed_version_id = t.feed_version_id
    where {{ recent_days('fv.service_date') }} and fv.service_date <= current_date
),

per_trip as (
    select
        trip_id, service_date,
        array_agg(vehicle_id order by position_timestamp, vehicle_id) as vehicle_ids,
        array_agg(position_timestamp order by position_timestamp, vehicle_id) as tss,
        array_agg(ST_Transform(geom::geometry, 32610) order by position_timestamp, vehicle_id) as pts
    from {{ ref('stg_rt__vehicle_positions') }}
    where trip_id is not null and service_date is not null
      and {{ recent_days() }}
    group by 1, 2
),

{% if reuse %}
-- what the table holds for these days, per trip
placed as (
    select trip_id, service_date, feed_version_id, count(*) as n, max(ts) as last_ts
    from {{ this }}
    where {{ recent_days() }}
    group by 1, 2, 3
),
{% endif %}

-- each trip with its shape, and whether the rows it has are still right
judged as (
    select
        p.trip_id, p.service_date, p.vehicle_ids, p.tss, p.pts, s.feed_version_id, s.line_m,
        {% if reuse %}d.trip_id is not null{% else %}false{% endif %} as is_placed
    from per_trip p
    join trip_shape s on s.trip_id = p.trip_id and s.service_date = p.service_date
    {% if reuse %}
    left join placed d
      on d.trip_id = p.trip_id and d.service_date = p.service_date
     and d.feed_version_id = s.feed_version_id
     and d.n = cardinality(p.tss) and d.last_ts = p.tss[cardinality(p.tss)]
    {% endif %}
)

select
    j.trip_id,
    j.service_date,
    j.vehicle_ids[w.idx] as vehicle_id,
    j.tss[w.idx] as ts,
    w.frac,
    w.dist_m as off_route_m,
    j.feed_version_id
from judged j
cross join lateral analytics.shape_walk(j.line_m, j.pts, j.tss) w
where not j.is_placed
{% if reuse %}
union all
select k.trip_id, k.service_date, k.vehicle_id, k.ts, k.frac, k.off_route_m, k.feed_version_id
from {{ this }} k
join judged j on j.trip_id = k.trip_id and j.service_date = k.service_date
where j.is_placed and {{ recent_days('k.service_date') }}
{% endif %}
