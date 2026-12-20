{#
  The row-per-prediction tables (fct_prediction_errors, fct_countdown_samples) are kept in
  full for the latest weeks only; what the site needs of older days is kept as monthly counts
  (mart_prediction_error_monthly, mart_countdown_monthly). A monthly model recounts the open
  months, this one and the last, from the detail, once a day, and leaves earlier months as they
  are. eugene_bus_reliability/retention.py removes detail only of months before those, and only
  after checking a month's counts against the detail.

  service_today()      ->  today's service date in Eugene (the day rolls over at 3 am).
  open_months_start()  ->  the first day of last month: detail from here on is always complete.
  monthly_due()        ->  a SQL condition: the table was last built a day or more ago.
  months_still_whole(detail)  ->  a SQL condition (starting with "and") on service_date: not in
      a month from which retention has removed a day of `detail`. The second lock on the same
      door: should the two ever disagree about which months are open, a month is kept as it
      was counted instead of being recounted from what is left of it.
  The as_of variable replaces today's date in tests.
#}
{% macro service_today() -%}
    {%- if var('as_of', none) -%}
        date '{{ var('as_of') }}'
    {%- else -%}
        ((now() at time zone '{{ var("timezone") }}') - interval '3 hours')::date
    {%- endif -%}
{%- endmacro %}

{% macro open_months_start() -%}
    (date_trunc('month', {{ service_today() }}) - interval '1 month')::date
{%- endmacro %}

{% macro months_still_whole(detail) -%}
    {%- set log = adapter.get_relation(database=target.database, schema='analytics', identifier='retention_log') -%}
    {%- if log %}
      and date_trunc('month', service_date) not in (
          select date_trunc('month', day) from analytics.retention_log
          where table_name = '{{ detail.schema }}.{{ detail.identifier }}')
    {%- endif %}
{%- endmacro %}

{% macro monthly_due() -%}
    coalesce((select max(built_at) from {{ this }}), '-infinity') < now() - interval '23 hours'
{%- endmacro %}

{#
  percentile_from_steps(q): the q-th percentile of a combination's errors from its counts per
  5-second step (columns error_bucket_s, n, upto, total of mart_prediction_error_ranges): the
  step holding the value at position q * (total - 1), as percentile_cont counts positions, and
  within it the position's share of the way through the step's n values.
#}
{% macro percentile_from_steps(q) -%}
    (array_agg(r.error_bucket_s + 5.0 * ({{ q }} * (r.total - 1) - (r.upto - r.n) + 0.5) / r.n
               order by r.error_bucket_s)
        filter (where r.upto > {{ q }} * (r.total - 1)))[1]::double precision
{%- endmacro %}
