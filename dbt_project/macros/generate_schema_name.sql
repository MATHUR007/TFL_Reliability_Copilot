{# Use the schema name exactly as configured (staging / intermediate / marts / ml / ref)
   instead of dbt's default "<target schema>_<custom schema>". It keeps SQL readable:
   `select * from marts.mart_current_status`. #}
{% macro generate_schema_name(custom_schema_name, node) -%}
    {%- if custom_schema_name is none -%}
        {{ target.schema }}
    {%- else -%}
        {{ custom_schema_name | trim }}
    {%- endif -%}
{%- endmacro %}
