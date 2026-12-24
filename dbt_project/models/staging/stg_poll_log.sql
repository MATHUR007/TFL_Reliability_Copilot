select
    poll_id,
    {{ parse_utc('polled_at_utc') }} as polled_at_utc,
    endpoint,
    ok,
    http_status,
    n_records,
    latency_ms,
    attempts,
    error
from {{ source('raw', 'poll_log') }}
