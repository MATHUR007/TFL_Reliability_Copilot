{# Tiny generic test: fail rows outside [min_value, max_value]. NULLs are allowed.
   (Written here so the project needs no external dbt packages and works offline.) #}
{% test value_in_range(model, column_name, min_value, max_value) %}
select {{ column_name }} from {{ model }}
where {{ column_name }} < {{ min_value }} or {{ column_name }} > {{ max_value }}
{% endtest %}
