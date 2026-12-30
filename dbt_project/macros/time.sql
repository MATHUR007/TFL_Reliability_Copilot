{# Our raw timestamps are stored as naive UTC TIMESTAMPs (no session-timezone surprises).
   to_london() converts one to naive Europe/London local time (handles BST/GMT). #}
{% macro to_london(col) -%}
    (({{ col }} at time zone 'UTC') at time zone 'Europe/London')
{%- endmacro %}

{# Parse an ISO-8601 string with a trailing Z into a naive UTC TIMESTAMP. #}
{% macro parse_utc(col) -%}
    (try_cast({{ col }} as timestamptz) at time zone 'UTC')
{%- endmacro %}

{# The reverse: a naive Europe/London local time to a naive UTC TIMESTAMP. #}
{% macro london_to_utc(col) -%}
    ((({{ col }}) at time zone 'Europe/London') at time zone 'UTC')
{%- endmacro %}
