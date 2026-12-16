{#
  The heavy models are built incrementally, one service day at a time: a build recomputes only
  the latest two service days already in the table (today's, still filling in, and yesterday's,
  which can still get late reports until the 3 am rollover) plus any newer ones, and keeps the
  rest. A finished day doesn't change, so recomputing it every 15 minutes was wasted work.

  The first build of a new database computes the whole lookback window instead (so does
  `dbt build --full-refresh`, which the scheduler never runs: docs/deploy.md, "Recomputing
  past days").

  recent_start()    ->  the first service date this build computes.
  recent_days(col)  ->  a SQL condition on col, the service date column of the model's input.
#}
{% macro recent_start() -%}
    {%- if is_incremental() -%}
        (select coalesce(max(service_date), date '2000-01-01') - 1 from {{ this }})
    {%- else -%}
        (current_date - {{ var('lookback_days') }})
    {%- endif -%}
{%- endmacro %}

{% macro recent_days(col='service_date') -%}
    {{ col }} >= {{ recent_start() }}
{%- endmacro %}