{#
  The heavy models are built incrementally, one service day at a time: a build recomputes only
  the latest service days already in the table plus any newer ones, and keeps the rest. A
  finished day doesn't change, so recomputing it every 15 minutes was wasted work.

  Which days: today's, still filling in, and yesterday's until it is final. A service day ends
  at the 3 am rollover; nothing arrives for it afterwards. The scheduler passes final_before:
  the service day that was current 3 hours before the last update without errors started
  (scheduler.final_before). Every day before that one has been recomputed once more, by that
  update, at least 3 hours after it ended, and is left alone from then on. Without the variable
  (a build by hand, the tests) and whenever updates have been failing, the build recomputes the
  latest two service days in the table, as it always did; the variable can only narrow that.

  The first build of a new database computes the whole lookback window instead (so does
  `dbt build --full-refresh`, which the scheduler never runs: docs/deploy.md, "Recomputing
  past days").

  recent_start()    ->  the first service date this build computes.
  recent_days(col)  ->  a SQL condition on col, the service date column of the model's input.
#}
{% macro recent_start() -%}
    {%- if is_incremental() -%}
        (select greatest(coalesce(max(service_date), date '2000-01-01') - 1,
                         date '{{ var('final_before', '2000-01-01') }}') from {{ this }})
    {%- else -%}
        (current_date - {{ var('lookback_days') }})
    {%- endif -%}
{%- endmacro %}

{% macro recent_days(col='service_date') -%}
    {{ col }} >= {{ recent_start() }}
{%- endmacro %}