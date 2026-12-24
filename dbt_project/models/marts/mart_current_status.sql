-- The latest observed status of each line (as of the newest poll in this dataset).
select
    line_id,
    line_name,
    mode_name,
    polled_at_utc          as observed_at_utc,
    status_severity_description,
    status_class,
    disruption_level,
    is_disrupted,
    reason
from {{ ref('int_line_poll_status') }}
qualify row_number() over (partition by line_id order by polled_at_utc desc) = 1
