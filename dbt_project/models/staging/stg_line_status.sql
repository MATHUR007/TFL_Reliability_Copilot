-- Staging = rename, cast, de-duplicate. No business logic here.
select
    poll_id,
    {{ parse_utc('polled_at_utc') }}      as polled_at_utc,
    line_id,
    line_name,
    mode_name,
    status_index,
    status_severity,
    status_severity_description,
    reason,
    disruption_category,
    {{ parse_utc('valid_from_utc') }}     as valid_from_utc,
    {{ parse_utc('valid_to_utc') }}       as valid_to_utc
from {{ source('raw', 'line_status') }}
qualify row_number() over (partition by poll_id, line_id, status_index order by polled_at_utc) = 1
