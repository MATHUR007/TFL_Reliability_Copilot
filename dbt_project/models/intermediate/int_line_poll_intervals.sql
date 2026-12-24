-- Line-level polls with the minutes each one is allowed to represent, plus London local time.
-- Reliability = share of OBSERVED minutes, so irregular polling and gaps do not bias results.
select
    s.poll_id,
    s.polled_at_utc,
    {{ to_london('s.polled_at_utc') }}                         as polled_at_london,
    cast({{ to_london('s.polled_at_utc') }} as date)           as local_date,
    extract('hour' from {{ to_london('s.polled_at_utc') }})::int as local_hour,
    isodow({{ to_london('s.polled_at_utc') }})::int            as day_of_week,
    isodow({{ to_london('s.polled_at_utc') }}) >= 6            as is_weekend,
    s.line_id,
    s.line_name,
    s.mode_name,
    s.status_severity,
    s.status_severity_description,
    s.reason,
    s.status_class,
    s.disruption_level,
    s.is_disrupted,
    s.is_open,
    t.next_polled_at_utc,
    t.gap_to_next_minutes,
    t.covered_minutes   as observed_minutes,
    t.unobserved_minutes
from {{ ref('int_line_poll_status') }} s
join {{ ref('int_poll_timeline') }} t using (poll_id)
