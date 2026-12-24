-- Every stretch where consecutive polls were further apart than max_gap_minutes.
select
    polled_at_utc                  as gap_start_utc,
    next_polled_at_utc             as gap_end_utc,
    gap_to_next_minutes            as gap_minutes,
    unobserved_minutes,
    cast({{ to_london('polled_at_utc') }} as date) as local_date
from {{ ref('int_poll_timeline') }}
where gap_to_next_minutes > {{ var('max_gap_minutes') }}
