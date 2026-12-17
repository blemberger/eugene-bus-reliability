{#
  Summary tables over all history (medians and percentiles, which can't be built up a day at
  a time) are recomputed at most once an hour instead of at every 15-minute build: an hour of
  new data barely moves numbers over days or weeks, and these were most of an ordinary build's
  time. The first build of a new database (and `dbt build --full-refresh`) always computes
  them.

  Use: config(**hourly_config()) and wrap the model's query with hourly_start() / hourly_end().
  Every row gets refresh_key = 1 and built_at; when the table is less than 55 minutes old the
  query returns no rows, so nothing is deleted or added and Postgres skips the work entirely.
  hourly_end('23 hours') makes it once a day, for a table no page reads. An empty table, and
  one built before its model was wrapped (no built_at), count as due.
#}
{% macro hourly_config() %}
    {{ return({'materialized': 'incremental', 'incremental_strategy': 'delete+insert', 'unique_key': 'refresh_key'}) }}
{% endmacro %}

{% macro hourly_start() -%}
select 1 as refresh_key, now() as built_at, hourly_rows.* from (
{%- endmacro %}

{% macro hourly_end(every='55 minutes') -%}
) hourly_rows
{%- if is_incremental() %}
{#- a table built before its model was wrapped has no built_at column to ask: it is due -#}
{%- set columns = adapter.get_columns_in_relation(this) | map(attribute='name') | map('lower') | list %}
{%- if 'built_at' in columns %}
where coalesce((select max(built_at) from {{ this }}), '-infinity') < now() - interval '{{ every }}'
{%- endif %}
{%- endif %}
{%- endmacro %}