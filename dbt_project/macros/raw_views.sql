{# Create raw.* views over the collector's JSONL files.

   Why a hook instead of dbt `external_location` sources?
   - the collector writes thousands of small files; one glob view hides that from models
   - if a dataset has no files yet (e.g. arrivals at night) we create an EMPTY, correctly typed
     view instead of letting read_json crash the whole build
   The raw files themselves are never modified by dbt (read-only use).

   Cloud build: the warehouse job feeds dbt a folder holding (a) daily COMPACTED files
   (`.jsonl.gz`, hence the `*.jsonl*` globs) and (b) the not-yet-compacted raw files of the
   current day. Compacted arrivals are pre-aggregated per (poll, line): such rows have
   vehicle_id NULL and carry `pre_n_predictions` / `pre_n_vehicles` instead (see
   int_arrivals_per_poll). Raw arrival rows leave those two columns NULL. #}
{% macro create_raw_views() %}
{% if execute %}
  {% set raw_dir = var('raw_dir') | replace('\\', '/') %}
  {% set specs = {
    'line_status': {
      'pattern': '/line_status/**/*.jsonl*',
      'columns': [
        ['poll_id', 'VARCHAR'], ['polled_at_utc', 'VARCHAR'], ['line_id', 'VARCHAR'],
        ['line_name', 'VARCHAR'], ['mode_name', 'VARCHAR'], ['status_index', 'BIGINT'],
        ['status_severity', 'BIGINT'], ['status_severity_description', 'VARCHAR'],
        ['reason', 'VARCHAR'], ['disruption_category', 'VARCHAR'],
        ['valid_from_utc', 'VARCHAR'], ['valid_to_utc', 'VARCHAR'], ['is_now', 'BOOLEAN'],
        ['line_modified_utc', 'VARCHAR']
      ]
    },
    'arrivals': {
      'pattern': '/arrivals/**/*.jsonl.gz',
      'columns': [
        ['poll_id', 'VARCHAR'], ['polled_at_utc', 'VARCHAR'], ['prediction_id', 'VARCHAR'],
        ['line_id', 'VARCHAR'], ['vehicle_id', 'VARCHAR'], ['naptan_id', 'VARCHAR'],
        ['station_name', 'VARCHAR'], ['platform_name', 'VARCHAR'], ['direction', 'VARCHAR'],
        ['destination_name', 'VARCHAR'], ['expected_arrival_utc', 'VARCHAR'],
        ['time_to_station_s', 'BIGINT'], ['current_location', 'VARCHAR'],
        ['pre_n_predictions', 'BIGINT'], ['pre_n_vehicles', 'BIGINT']
      ]
    },
    'poll_log': {
      'pattern': '/poll_log/**/*.jsonl*',
      'columns': [
        ['poll_id', 'VARCHAR'], ['polled_at_utc', 'VARCHAR'], ['endpoint', 'VARCHAR'],
        ['ok', 'BOOLEAN'], ['http_status', 'BIGINT'], ['n_records', 'BIGINT'],
        ['latency_ms', 'BIGINT'], ['attempts', 'BIGINT'], ['error', 'VARCHAR']
      ]
    }
  } %}
  {% do run_query('create schema if not exists raw') %}
  {% for name, spec in specs.items() %}
    {% set pattern = raw_dir ~ spec['pattern'] %}
    {% set n_files = run_query("select count(*) from glob('" ~ pattern ~ "')").columns[0].values()[0] %}
    {% if n_files > 0 %}
      {% set cols = [] %}
      {% for c in spec['columns'] %}{% do cols.append("'" ~ c[0] ~ "': '" ~ c[1] ~ "'") %}{% endfor %}
      {% do run_query("create or replace view raw." ~ name ~ " as select * from read_json('" ~ pattern ~ "', format='newline_delimited', columns={" ~ cols | join(', ') ~ "})") %}
    {% else %}
      {% set cols = [] %}
      {% for c in spec['columns'] %}{% do cols.append("cast(null as " ~ c[1] ~ ") as " ~ c[0]) %}{% endfor %}
      {% do run_query("create or replace view raw." ~ name ~ " as select " ~ cols | join(', ') ~ " where false") %}
    {% endif %}
  {% endfor %}
{% endif %}
{% endmacro %}
