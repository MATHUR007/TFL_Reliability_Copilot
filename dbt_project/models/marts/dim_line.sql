select
    line_id,
    arg_max(line_name, polled_at_utc) as line_name,
    arg_max(mode_name, polled_at_utc) as mode_name,
    min(polled_at_utc)                as first_seen_utc,
    max(polled_at_utc)                as last_seen_utc
from {{ ref('stg_line_status') }}
group by line_id
